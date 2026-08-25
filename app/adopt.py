"""
adopt: fold an existing, already-on-disk local model file into model-agent's
managed canonical store, using model-manager + MinIO as the source of truth
for verification.

Flow:
  1. Discover  — ask model-manager what this repo_id contains (POST /repositories,
                 or read from cache if already known via GET /models).
  2. Locate    — find the artifact(s) matching the local file(s) by name/size.
  3. Download  — trigger model-manager to pull a fresh copy into MinIO, which
                 computes a real SHA-256 in the process.
  4. Verify    — call /artifacts/{id}/verify and read back MinIO's checksum.
  5. Compare   — sha256 the local file ourselves, compare against MinIO's value.
  6. Place     — on match, move the local file into the canonical store and
                 hardlink it back into the original path.
  7. Register  — write the result into the local SQLite registry.

This is intentionally conservative: any mismatch or missing information aborts
loudly rather than silently trusting an unverified file.
"""

import hashlib
import os
import sys
from pathlib import Path
from typing import Optional

import httpx

from app.registry import Registry


CHUNK_SIZE = 64 * 1024 * 1024  # 64 MB, matches model-manager's own downloader


class AdoptError(Exception):
    """Raised for any failure that should abort the adopt operation with a clear message."""


def sha256_file(path: Path) -> str:
    """Compute SHA-256 of a local file, streaming in chunks (safe for multi-GB files)."""
    sha256 = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            sha256.update(chunk)
    return sha256.hexdigest()


def discover_repository(model_manager_url: str, repo_id: str) -> dict:
    """POST /repositories — returns the full normalized structure for a repo_id."""
    with httpx.Client(timeout=120.0) as client:
        response = client.post(
            f"{model_manager_url}/repositories",
            json={"repo_id": repo_id},
        )
    if response.status_code != 200:
        raise AdoptError(
            f"model-manager could not discover '{repo_id}' "
            f"(status {response.status_code}): {response.text}"
        )
    return response.json()


def find_artifact_by_local_file(repo_data: dict, local_filename: str) -> Optional[dict]:
    """
    Search every unit's direct artifacts and every component's artifacts for one
    whose files list contains exactly this filename. Returns the artifact dict,
    plus enough context (unit_id) to register it properly.
    """
    for unit in repo_data.get("units", []):
        for art in unit.get("artifacts", []):
            if _artifact_matches_filename(art, local_filename):
                return {"artifact": art, "unit_id": unit["id"], "unit_name": unit["name"]}
        for comp in unit.get("components", []):
            for art in comp.get("artifacts", []):
                if _artifact_matches_filename(art, local_filename):
                    return {"artifact": art, "unit_id": unit["id"], "unit_name": unit["name"]}
    return None


def _artifact_matches_filename(artifact: dict, local_filename: str) -> bool:
    for f in artifact.get("files", []):
        path = f["path"] if isinstance(f, dict) else f
        if Path(path).name == local_filename:
            return True
    return False


def trigger_download(model_manager_url: str, artifact_id: str) -> dict:
    """POST /artifacts/{id}/download — triggers a real HF -> MinIO pull with checksum."""
    with httpx.Client(timeout=None) as client:  # no timeout: multi-GB downloads can take a while
        response = client.post(f"{model_manager_url}/artifacts/{artifact_id}/download")
    if response.status_code != 200:
        raise AdoptError(
            f"download failed for artifact '{artifact_id}' "
            f"(status {response.status_code}): {response.text}"
        )
    return response.json()


def verify_artifact(model_manager_url: str, artifact_id: str) -> dict:
    """POST /artifacts/{id}/verify — returns per-file status including MinIO's checksum."""
    with httpx.Client(timeout=300.0) as client:
        response = client.post(f"{model_manager_url}/artifacts/{artifact_id}/verify")
    if response.status_code != 200:
        raise AdoptError(
            f"verify failed for artifact '{artifact_id}' "
            f"(status {response.status_code}): {response.text}"
        )
    return response.json()


def adopt(
    *,
    local_path: str,
    repo_id: str,
    model_manager_url: str,
    cache_root: str,
    registry_db_path: str,
) -> None:
    """
    Fold a local file into the managed canonical store, verifying it against
    a fresh Hugging Face -> MinIO download before trusting it.
    """
    local_file = Path(local_path).resolve()
    if not local_file.is_file():
        raise AdoptError(f"local path does not exist or is not a file: {local_file}")

    print(f"[1/6] Discovering '{repo_id}' via model-manager...", file=sys.stderr)
    repo_data = discover_repository(model_manager_url, repo_id)

    print(f"[2/6] Matching '{local_file.name}' to a known artifact...", file=sys.stderr)
    match = find_artifact_by_local_file(repo_data, local_file.name)
    if match is None:
        raise AdoptError(
            f"no artifact in '{repo_id}' has a file named '{local_file.name}'. "
            f"Check the repo_id is correct, or that the file wasn't renamed."
        )

    artifact = match["artifact"]
    artifact_id = artifact["id"]
    unit_id = match["unit_id"]
    expected_size = artifact.get("size_bytes")

    local_size = local_file.stat().st_size
    if expected_size is not None and local_size != expected_size:
        raise AdoptError(
            f"size mismatch before even downloading: local file is {local_size} bytes, "
            f"model-manager expects {expected_size} bytes for artifact '{artifact_id}'. "
            f"This is likely the wrong file or a different model version — aborting."
        )

    print(f"[3/6] Triggering fresh download of '{artifact_id}' into MinIO...", file=sys.stderr)
    trigger_download(model_manager_url, artifact_id)

    print(f"[4/6] Verifying MinIO copy and reading back its checksum...", file=sys.stderr)
    verify_result = verify_artifact(model_manager_url, artifact_id)
    minio_file_result = next(
        (f for f in verify_result.get("files", []) if Path(f["path"]).name == local_file.name),
        None,
    )
    if minio_file_result is None:
        raise AdoptError(
            f"verify response for '{artifact_id}' had no entry matching '{local_file.name}'"
        )
    if minio_file_result["status"] != "verified":
        raise AdoptError(
            f"MinIO's own copy failed verification (status: {minio_file_result['status']}) "
            f"— the download itself may be corrupt. Not safe to compare against. Aborting."
        )
    minio_checksum = minio_file_result.get("checksum")
    if not minio_checksum:
        raise AdoptError(
            f"MinIO verify succeeded but returned no checksum for '{local_file.name}' — "
            f"cannot confirm the local file matches. Aborting rather than guessing."
        )

    print(f"[5/6] Computing local file checksum (this may take a while for large files)...", file=sys.stderr)
    local_checksum = sha256_file(local_file)

    if local_checksum != minio_checksum:
        raise AdoptError(
            f"CHECKSUM MISMATCH for '{local_file.name}':\n"
            f"  local:  {local_checksum}\n"
            f"  minio:  {minio_checksum}\n"
            f"The local file does NOT match what Hugging Face currently serves. "
            f"Not adopting it — investigate before proceeding."
        )

    print(f"      Match confirmed: {local_checksum}", file=sys.stderr)

    print(f"[6/6] Placing into canonical store and registering...", file=sys.stderr)
    canonical_dir = Path(cache_root) / artifact_id
    canonical_dir.mkdir(parents=True, exist_ok=True)
    canonical_path = canonical_dir / local_file.name

    if canonical_path.exists():
        # Already placed — can happen on a re-run, or if the file was moved manually
        # ahead of time. Confirm it's genuinely the same file (same inode) before trusting
        # it, rather than assuming a same-named file is automatically the same content.
        if local_file.stat().st_ino != canonical_path.stat().st_ino:
            raise AdoptError(
                f"canonical path already exists but is a DIFFERENT file (different inode) "
                f"than {local_file}: {canonical_path}. Refusing to overwrite — investigate manually."
            )
        print(f"      Already placed at canonical path (same inode) — skipping move/link.", file=sys.stderr)
    else:
        # Move into canonical store, then hardlink back into the original location so
        # whatever was reading from local_path keeps working with zero interruption.
        os.rename(local_file, canonical_path)  # same filesystem, so this is an atomic move
        os.link(canonical_path, local_file)

    registry = Registry(registry_db_path)
    registry.upsert_blob(
        artifact_id=artifact_id,
        repo_id=repo_id,
        unit_id=unit_id,
        name=artifact["name"],
        canonical_path=str(canonical_path),
        size_bytes=local_size,
        checksum=local_checksum,
    )

    print(f"Done. Canonical blob: {canonical_path}", file=sys.stderr)
    print(f"      Reachable at original path via hardlink: {local_file}", file=sys.stderr)
