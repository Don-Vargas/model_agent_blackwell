"""
list: show every repo model-agent currently manages, sorted by most recently
used first, with total size per repo.

This reads only from the local SQLite registry — no network calls to
model-manager or MinIO — so it works even if either is unreachable.
"""

from datetime import datetime, timezone

from app.registry import Registry


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PiB"


def _human_age(iso_timestamp: str) -> str:
    """Render an ISO timestamp as a short relative age, e.g. '2h ago', '3d ago'."""
    then = datetime.fromisoformat(iso_timestamp)
    now = datetime.now(timezone.utc)
    delta = now - then

    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def list_repos(registry_db_path: str) -> list[dict]:
    """
    Returns repo summaries sorted by last_used_at descending (most recent first).
    Each entry: repo_id, total_size_bytes, last_used_at, any_pinned, artifact_count.
    """
    registry = Registry(registry_db_path)
    return registry.list_repos_summary()


def print_repo_table(registry_db_path: str) -> None:
    """Human-readable table for CLI use."""
    summaries = list_repos(registry_db_path)

    if not summaries:
        print("No models currently managed by model-agent.")
        return

    name_width = max(len(s["repo_id"]) for s in summaries) + 2
    name_width = max(name_width, len("REPO") + 2)

    header = f"{'REPO':<{name_width}}{'SIZE':<12}{'LAST USED':<14}{'ARTIFACTS':<11}{'PINNED'}"
    print(header)
    print("-" * len(header))

    for s in summaries:
        pinned_marker = "yes" if s["any_pinned"] else "-"
        print(
            f"{s['repo_id']:<{name_width}}"
            f"{_human_size(s['total_size_bytes']):<12}"
            f"{_human_age(s['last_used_at']):<14}"
            f"{s['artifact_count']:<11}"
            f"{pinned_marker}"
        )

    total_bytes = sum(s["total_size_bytes"] for s in summaries)
    print("-" * len(header))
    print(f"Total: {len(summaries)} repo(s), {_human_size(total_bytes)}")
