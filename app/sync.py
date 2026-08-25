"""
sync: materialize the artifacts of a model-manager unit onto local disk,
pulling bytes directly from MinIO, and lay them out flat for a given
backend (starting with vLLM).

Unlike `adopt`, which folds an *already-local* file into the managed store,
`sync` handles the case where nothing exists locally yet: model-manager's
role ends at "the artifact is available in MinIO"; model-agent's job is to
get those bytes onto the inference VM's disk itself.

Flow, per requested repo_id:
  1. Discover     — POST /repositories on model-manager.
  2. Select unit  — pick the single ModelUnit appropriate for `backend`.
                    Ambiguity (more than one candidate) is a hard failure;
                    the caller can disambiguate with --unit-id.
  3. For each direct artifact of that unit:
       a. Check the local registry — if already present on disk, treat it
          as a cache hit, touch it, skip re-downloading.
       b. Otherwise, ensure model-manager has pulled it into MinIO
          (POST /artifacts/{id}/download), then pull the bytes from MinIO
          into the canonical store ourselves, computing SHA-256 as we go.
       c. Compare our computed checksum against what model-manager's
          /verify reports for the same object. Mismatch deletes the
          corrupt local copy and aborts loudly.
       d. Register the artifact in the local registry.
  4. Place every synced file into one flat backend directory via hardlinks
     from the canonical store, preserving each file's name (so config.json,
     tokenizer files, and weights end up as siblings the way vLLM expects).
  5. Return the local directory path — the caller (e.g. a startup script)
     uses this directly as vLLM's --model argument.
"""

import hashlib
import os
import sys
from pathlib import Path
from typing import Optional

import boto3

from app.adopt import (
    discover_repository,
    trigger_download,
    verify_artifact,
)
from app.registry import Registry


CHUNK_SIZE = 64 * 1024 * 1024  # 64 MB, matches model-manager's own downloader


class SyncError(Exception):
    """Raised for any failure that should abort the sync operation with a clear message."""


# Which unit_types are eligible per backend. vLLM wants a plain, non-pipeline
# model directory — either a monolithic sharded checkpoint or a single_checkpoint.
BACKEND_UNIT_TYPES = {
    "vllm": {"monolithic", "single_checkpoint"},
}


def _file_path(entry) -> str:
    return entry["path"] if isinstance(entry, dict) else entry


def select_unit(repo_data: dict, backend: str, unit_id: Optional[str] = None) -> dict:
    """
    Pick the ModelUnit to sync for a given backend. If unit_id is given, it's
    used directly (still validated against the repo's actual units).
    Otherwise, filters units by the backend's eligible unit_types and
    requires exactly one match — more than one is an ambiguity the caller
    must resolve explicitly, never guessed at silently.
    """
    units = repo_data.get("units", [])

    if unit_id is not None:
        for unit in units:
            if unit["id"] == unit_id:
                return unit
        raise SyncError(
            f"unit_id '{unit_id}' not found in repo '{repo_data.get('id')}'. "
            f"Available unit ids: {[u['id'] for u in units]}"
        )

    eligible_types = BACKEND_UNIT_TYPES.get(backend)
    if eligible_types is None:
        raise SyncError(
            f"no unit-selection policy defined for backend '{backend}'. "
            f"Known backends: {sorted(BACKEND_UNIT_TYPES)}"
        )

    candidates = [u for u in units if u["unit_type"] in eligible_types]

    if not candidates:
        raise SyncError(
            f"no unit of type {sorted(eligible_types)} found in repo "
            f"'{repo_data.get('id')}' for backend '{backend}'. "
            f"Available units: {[(u['id'], u['unit_type']) for u in units]}"
        )

    if len(candidates) > 1:
        raise SyncError(
            f"repo '{repo_data.get('id')}' has {len(candidates)} candidate units "
            f"for backend '{backend}': {[u['id'] for u in candidates]}. "
            f"Pass --unit-id explicitly to disambiguate."
        )

    return candidates[0]


def _build_s3_client(minio_endpoint: str, minio_access_key: str, minio_secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=minio_endpoint,
        aws_access_key_id=minio_access_key,
        aws_secret_access_key=minio_secret_key,
        region_name="us-east-1",
    )


def _download_object_from_minio(s3_client, bucket: str, key: str, local_path: Path) -> str:
    """
    Stream an object from MinIO to local disk, computing SHA-256 as it goes.
    Downloads to a temporary sibling file first, then renames into place, so
    a failed or interrupted download never leaves a partial file at the
    final path (the rename is atomic since both paths are on one filesystem).
    """
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = local_path.with_name(local_path.name + ".partial")

    sha256 = hashlib.sha256()
    response = s3_client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]

    try:
        with open(tmp_path, "wb") as f:
            while True:
                chunk = body.read(CHUNK_SIZE)
                if not chunk:
                    break
                sha256.update(chunk)
                f.write(chunk)
    finally:
        body.close()

    os.rename(tmp_path, local_path)
    return sha256.hexdigest()


def _sync_single_artifact(
    *,
    artifact: dict,
    repo_id: str,
    unit_id: str,
    model_manager_url: str,
    cache_root: str,
    registry: Registry,
    s3_client,
) -> list[Path]:
    """
    Ensure every file of a single artifact exists, verified, in the
    canonical store. Returns the list of local canonical file paths.
    """
    artifact_id = artifact["id"]
    canonical_dir = Path(cache_root) / artifact_id
    canonical_dir.mkdir(parents=True, exist_ok=True)

    files = artifact.get("files", [])
    if not files:
        return []

    existing = registry.get_blob(artifact_id)
    all_present = existing is not None and all(
        (canonical_dir / Path(_file_path(f)).name).is_file() for f in files
    )

    if all_present:
        print(f"      cache hit: {artifact['name']} already present locally", file=sys.stderr)
        registry.touch(artifact_id)
        return [canonical_dir / Path(_file_path(f)).name for f in files]

    print(f"      not cached — ensuring '{artifact['name']}' is in MinIO...", file=sys.stderr)
    download_result = trigger_download(model_manager_url, artifact_id)
    bucket = download_result["bucket"]
    prefix = download_result["prefix"]

    print(f"      verifying MinIO copy...", file=sys.stderr)
    verify_result = verify_artifact(model_manager_url, artifact_id)
    verify_by_name = {Path(f["path"]).name: f for f in verify_result.get("files", [])}

    produced_paths = []
    total_size = 0
    last_checksum = None

    for f in files:
        filename = Path(_file_path(f)).name
        minio_info = verify_by_name.get(filename)
        if minio_info is None:
            raise SyncError(f"verify response for '{artifact_id}' had no entry for '{filename}'")
        if minio_info["status"] != "verified":
            raise SyncError(
                f"MinIO's own copy of '{filename}' failed verification "
                f"(status: {minio_info['status']}) — not safe to pull. Aborting."
            )
        expected_checksum = minio_info.get("checksum")
        if not expected_checksum:
            raise SyncError(
                f"MinIO verify succeeded but returned no checksum for '{filename}' — "
                f"cannot confirm integrity after download. Aborting rather than guessing."
            )

        object_key = f"{prefix}{filename}"
        local_path = canonical_dir / filename

        print(f"      pulling '{filename}' from MinIO...", file=sys.stderr)
        actual_checksum = _download_object_from_minio(s3_client, bucket, object_key, local_path)

        if actual_checksum != expected_checksum:
            local_path.unlink(missing_ok=True)
            raise SyncError(
                f"CHECKSUM MISMATCH after downloading '{filename}':\n"
                f"  downloaded: {actual_checksum}\n"
                f"  expected:   {expected_checksum}\n"
                f"Deleted the corrupt local copy. Aborting."
            )

        print(f"      confirmed: {actual_checksum}", file=sys.stderr)
        produced_paths.append(local_path)
        total_size += local_path.stat().st_size
        last_checksum = actual_checksum

    registry.upsert_blob(
        artifact_id=artifact_id,
        repo_id=repo_id,
        unit_id=unit_id,
        name=artifact["name"],
        canonical_path=str(canonical_dir / Path(_file_path(files[0])).name),
        size_bytes=total_size,
        checksum=last_checksum if len(files) == 1 else None,  # ambiguous for multi-file artifacts
    )

    return produced_paths


def sync(
    *,
    repo_id: str,
    backend: str,
    model_manager_url: str,
    cache_root: str,
    registry_db_path: str,
    placement_root: str,
    minio_endpoint: str,
    minio_access_key: str,
    minio_secret_key: str,
    unit_id: Optional[str] = None,
) -> Path:
    """
    Ensure every artifact of the selected unit is present and verified in the
    canonical store, then hardlink them into a flat backend-specific
    directory. Returns that directory's path.
    """
    print(f"[1/4] Discovering '{repo_id}' via model-manager...", file=sys.stderr)
    repo_data = discover_repository(model_manager_url, repo_id)

    print(f"[2/4] Selecting unit for backend '{backend}'...", file=sys.stderr)
    unit = select_unit(repo_data, backend, unit_id=unit_id)
    print(f"      unit: {unit['id']} ({unit['unit_type']})", file=sys.stderr)

    artifacts = unit.get("artifacts", [])
    if not artifacts:
        raise SyncError(
            f"unit '{unit['id']}' has no direct artifacts to sync. "
            f"(Pipeline units place artifacts under components, which this "
            f"backend's flat-directory placement doesn't support yet.)"
        )

    registry = Registry(registry_db_path)
    s3_client = _build_s3_client(minio_endpoint, minio_access_key, minio_secret_key)

    print(f"[3/4] Syncing {len(artifacts)} artifact(s)...", file=sys.stderr)
    all_canonical_paths: list[Path] = []
    for artifact in artifacts:
        paths = _sync_single_artifact(
            artifact=artifact,
            repo_id=repo_id,
            unit_id=unit["id"],
            model_manager_url=model_manager_url,
            cache_root=cache_root,
            registry=registry,
            s3_client=s3_client,
        )
        all_canonical_paths.extend(paths)

    print(f"[4/4] Placing into flat directory for '{backend}'...", file=sys.stderr)
    safe_repo_id = repo_id.replace("/", "--")
    target_dir = Path(placement_root) / safe_repo_id
    target_dir.mkdir(parents=True, exist_ok=True)

    for canonical_path in all_canonical_paths:
        target_path = target_dir / canonical_path.name
        if target_path.exists():
            if target_path.stat().st_ino == canonical_path.stat().st_ino:
                continue  # already linked correctly
            target_path.unlink()  # stale file from a previous version — replace it
        os.link(canonical_path, target_path)

    print(f"Done. Model directory: {target_dir}", file=sys.stderr)
    registry.record_placement(repo_id=repo_id, backend=backend, target_path=str(target_dir))
    return target_dir
