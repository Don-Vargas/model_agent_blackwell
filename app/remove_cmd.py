"""
remove: delete a repo's canonical blobs from disk and from the registry.

Repo-level, not artifact-level — matches how `list` presents things and how
a person actually thinks about freeing space ("get FLUX off this disk").

Deliberately manual and conservative:
  - Refuses if anything under the repo is pinned, unless --force.
  - Deletes only the canonical files this registry knows about. Any existing
    hardlinks into service directories (e.g. comfyui's checkpoints folder)
    are NOT tracked or cleaned up here — per the current design, deleting the
    canonical copy does not break a hardlink that's already in place (the
    inode persists until every link to it is gone), but that other copy will
    become an orphan the registry no longer knows about. This is a known,
    accepted limitation for v1; automatic placement-tracking is a later step.
"""

import sys
from pathlib import Path
import shutil

from app.registry import Registry


class RemoveError(Exception):
    """Raised for any failure that should abort the remove operation with a clear message."""


def remove_repo(
    *,
    repo_id: str,
    registry_db_path: str,
    force: bool = False,
) -> None:
    registry = Registry(registry_db_path)
    blobs = registry.list_blobs_for_repo(repo_id)

    if not blobs:
        raise RemoveError(f"no managed blobs found for repo_id '{repo_id}'")

    pinned = [b for b in blobs if b.pinned]
    if pinned and not force:
        pinned_names = ", ".join(b.name for b in pinned)
        raise RemoveError(
            f"repo '{repo_id}' has {len(pinned)} pinned artifact(s) ({pinned_names}). "
            f"Refusing to remove without --force."
        )

    total_freed = 0
    errors = []

    for blob in blobs:
        canonical_path = Path(blob.canonical_path)
        try:
            if canonical_path.exists():
                size = canonical_path.stat().st_size
                canonical_path.unlink()
                total_freed += size
                print(f"  Removed: {canonical_path} ({_human_size(size)})", file=sys.stderr)

                # Clean up the now-possibly-empty artifact directory
                parent = canonical_path.parent
                if parent.exists() and not any(parent.iterdir()):
                    parent.rmdir()
            else:
                print(
                    f"  Warning: canonical path already missing on disk, "
                    f"removing registry entry anyway: {canonical_path}",
                    file=sys.stderr,
                )
        except OSError as exc:
            errors.append(f"{canonical_path}: {exc}")
            continue
            
    placement_paths = registry.list_placements_for_repo(repo_id)
    for path_str in placement_paths:
        path = Path(path_str)
        try:
            if path.exists():
                shutil.rmtree(path)
                print(f"  Removed placement directory: {path}", file=sys.stderr)
            else:
                print(f"  Warning: placement directory already missing: {path}", file=sys.stderr)
        except OSError as exc:
            errors.append(f"{path}: {exc}")

    registry.delete_placements_for_repo(repo_id)

    deleted_count = registry.delete_repo(repo_id)

    if errors:
        error_list = "\n".join(f"  - {e}" for e in errors)
        raise RemoveError(
            f"removed {deleted_count} registry entries, but failed to delete "
            f"{len(errors)} file(s):\n{error_list}"
        )

    print(
        f"Removed '{repo_id}' — freed {_human_size(total_freed)} "
        f"({deleted_count} artifact(s)).",
        file=sys.stderr,
    )
    print(
        "Note: any existing hardlinks into service directories (e.g. comfyui) "
        "still point to freed inodes' data until those links are also removed "
        "or overwritten. Check service directories manually if needed.",
        file=sys.stderr,
    )


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PiB"
