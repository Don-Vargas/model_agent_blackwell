"""
model-agent CLI entrypoint.

Usage:
    python3 -m app.cli list
    python3 -m app.cli remove --repo-id <repo_id> [--force]
    python3 -m app.cli adopt --local-path <path> --repo-id <repo_id>

Configuration is read from environment variables (populated via .env in
docker compose): MODEL_MANAGER_URL, CACHE_ROOT, REGISTRY_DB_PATH.
"""

import argparse
import os
import sys

from app.adopt import AdoptError, adopt
from app.list_cmd import print_repo_table
from app.remove_cmd import RemoveError, remove_repo
from app.sync import SyncError, sync


def cmd_list(args: argparse.Namespace) -> int:
    registry_db_path = _env_or_die("REGISTRY_DB_PATH")
    print_repo_table(registry_db_path)
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    registry_db_path = _env_or_die("REGISTRY_DB_PATH")
    try:
        remove_repo(
            repo_id=args.repo_id,
            registry_db_path=registry_db_path,
            force=args.force,
        )
        return 0
    except RemoveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_adopt(args: argparse.Namespace) -> int:
    model_manager_url = _env_or_die("MODEL_MANAGER_URL")
    cache_root = _env_or_die("CACHE_ROOT")
    registry_db_path = _env_or_die("REGISTRY_DB_PATH")
    try:
        adopt(
            local_path=args.local_path,
            repo_id=args.repo_id,
            model_manager_url=model_manager_url,
            cache_root=cache_root,
            registry_db_path=registry_db_path,
        )
        return 0
    except AdoptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _env_or_die(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"error: required environment variable '{name}' is not set", file=sys.stderr)
        sys.exit(2)
    return value


def cmd_sync(args: argparse.Namespace) -> int:
    model_manager_url = _env_or_die("MODEL_MANAGER_URL")
    cache_root = _env_or_die("CACHE_ROOT")
    registry_db_path = _env_or_die("REGISTRY_DB_PATH")
    minio_endpoint = _env_or_die("MINIO_ENDPOINT")
    minio_access_key = _env_or_die("MINIO_ACCESS_KEY")
    minio_secret_key = _env_or_die("MINIO_SECRET_KEY")
    try:
        target_dir = sync(
            repo_id=args.repo_id,
            backend=args.backend,
            model_manager_url=model_manager_url,
            cache_root=cache_root,
            registry_db_path=registry_db_path,
            placement_root=args.placement_root,
            minio_endpoint=minio_endpoint,
            minio_access_key=minio_access_key,
            minio_secret_key=minio_secret_key,
            unit_id=args.unit_id,
        )
        print(str(target_dir))  # stdout only — this is what a wrapper script captures
        return 0
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="model-agent", description="Local model runtime provisioner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="Show managed repos, most recently used first")
    list_parser.set_defaults(func=cmd_list)

    remove_parser = subparsers.add_parser("remove", help="Remove a repo's canonical blobs")
    remove_parser.add_argument("--repo-id", required=True, help="Repository ID, e.g. 'Qwen/Qwen-Image'")
    remove_parser.add_argument("--force", action="store_true", help="Remove even if pinned")
    remove_parser.set_defaults(func=cmd_remove)

    adopt_parser = subparsers.add_parser("adopt", help="Fold an existing local file into the managed store")
    adopt_parser.add_argument("--local-path", required=True, help="Path to the existing local model file")
    adopt_parser.add_argument("--repo-id", required=True, help="Repository ID this file belongs to")
    adopt_parser.set_defaults(func=cmd_adopt)

    sync_parser = subparsers.add_parser("sync", help="Materialize a repo's model files for a backend")
    sync_parser.add_argument("--repo-id", required=True)
    sync_parser.add_argument("--backend", required=True, choices=sorted(__import__("app.sync", fromlist=["BACKEND_UNIT_TYPES"]).BACKEND_UNIT_TYPES))
    sync_parser.add_argument("--placement-root", required=True, help="Host directory the backend mounts as its model dir")
    sync_parser.add_argument("--unit-id", default=None, help="Force a specific unit id, bypassing auto-selection")
    sync_parser.set_defaults(func=cmd_sync)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
