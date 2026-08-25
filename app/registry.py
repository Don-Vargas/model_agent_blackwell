"""
SQLite-backed local registry of everything model-agent has materialized on disk.

This is model-agent's own source of truth — independent of model-manager's database.
It tracks canonical blob locations, sizes, checksums, and last-used timestamps so
`list` and `remove` can operate even if model-manager or MinIO are briefly unreachable.
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


SCHEMA = """
CREATE TABLE IF NOT EXISTS blobs (
    artifact_id     TEXT PRIMARY KEY,
    repo_id         TEXT NOT NULL,
    unit_id         TEXT NOT NULL,
    name            TEXT NOT NULL,
    canonical_path  TEXT NOT NULL,
    size_bytes      INTEGER,
    checksum        TEXT,
    created_at      TEXT NOT NULL,
    last_used_at    TEXT NOT NULL,
    pinned          INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_blobs_repo_id ON blobs(repo_id);
CREATE INDEX IF NOT EXISTS idx_blobs_last_used ON blobs(last_used_at);

CREATE TABLE IF NOT EXISTS placements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id         TEXT NOT NULL,
    backend         TEXT NOT NULL,
    target_path     TEXT NOT NULL UNIQUE,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_placements_repo_id ON placements(repo_id);
"""


@dataclass
class BlobRecord:
    artifact_id: str
    repo_id: str
    unit_id: str
    name: str
    canonical_path: str
    size_bytes: Optional[int]
    checksum: Optional[str]
    created_at: str
    last_used_at: str
    pinned: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "BlobRecord":
        return cls(
            artifact_id=row["artifact_id"],
            repo_id=row["repo_id"],
            unit_id=row["unit_id"],
            name=row["name"],
            canonical_path=row["canonical_path"],
            size_bytes=row["size_bytes"],
            checksum=row["checksum"],
            created_at=row["created_at"],
            last_used_at=row["last_used_at"],
            pinned=bool(row["pinned"]),
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Registry:
    """Thin wrapper around the local SQLite registry. One instance per CLI invocation."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # -------------------------------------------------------------------
    # Writes
    # -------------------------------------------------------------------

    def upsert_blob(
        self,
        artifact_id: str,
        repo_id: str,
        unit_id: str,
        name: str,
        canonical_path: str,
        size_bytes: Optional[int],
        checksum: Optional[str],
        pinned: bool = False,
    ) -> BlobRecord:
        """Insert a new blob record, or update it (and refresh last_used_at) if it already exists."""
        now = _now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT created_at FROM blobs WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            created_at = existing["created_at"] if existing else now

            conn.execute(
                """
                INSERT INTO blobs
                    (artifact_id, repo_id, unit_id, name, canonical_path,
                     size_bytes, checksum, created_at, last_used_at, pinned)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                    repo_id        = excluded.repo_id,
                    unit_id        = excluded.unit_id,
                    name           = excluded.name,
                    canonical_path = excluded.canonical_path,
                    size_bytes     = excluded.size_bytes,
                    checksum       = excluded.checksum,
                    last_used_at   = excluded.last_used_at,
                    pinned         = excluded.pinned
                """,
                (
                    artifact_id, repo_id, unit_id, name, canonical_path,
                    size_bytes, checksum, created_at, now, int(pinned),
                ),
            )

        return self.get_blob(artifact_id)  # type: ignore[return-value]

    def touch(self, artifact_id: str) -> None:
        """Update last_used_at for a blob that was found already present (a cache hit)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE blobs SET last_used_at = ? WHERE artifact_id = ?",
                (_now(), artifact_id),
            )

    def set_pinned(self, artifact_id: str, pinned: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE blobs SET pinned = ? WHERE artifact_id = ?",
                (int(pinned), artifact_id),
            )

    def delete_blob(self, artifact_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM blobs WHERE artifact_id = ?", (artifact_id,))

    def delete_repo(self, repo_id: str) -> int:
        """Delete every blob belonging to a repo_id. Returns the number of rows deleted."""
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM blobs WHERE repo_id = ?", (repo_id,))
            return cursor.rowcount

    # -------------------------------------------------------------------
    # Reads
    # -------------------------------------------------------------------

    def get_blob(self, artifact_id: str) -> Optional[BlobRecord]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM blobs WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            return BlobRecord.from_row(row) if row else None

    def list_blobs_for_repo(self, repo_id: str) -> list[BlobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM blobs WHERE repo_id = ? ORDER BY name", (repo_id,)
            ).fetchall()
            return [BlobRecord.from_row(r) for r in rows]

    def list_all_blobs(self) -> list[BlobRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM blobs ORDER BY last_used_at DESC").fetchall()
            return [BlobRecord.from_row(r) for r in rows]

    def list_repos_summary(self) -> list[dict]:
        """
        One row per repo_id: total size, most recent last_used_at, whether anything
        in it is pinned. This is what the `list` CLI command actually displays.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    repo_id,
                    SUM(COALESCE(size_bytes, 0))   AS total_size_bytes,
                    MAX(last_used_at)               AS last_used_at,
                    MAX(pinned)                      AS any_pinned,
                    COUNT(*)                         AS artifact_count
                FROM blobs
                GROUP BY repo_id
                ORDER BY last_used_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def find_by_repo_and_unit(self, repo_id: str, unit_id: str) -> list[BlobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM blobs WHERE repo_id = ? AND unit_id = ? ORDER BY name",
                (repo_id, unit_id),
            ).fetchall()
            return [BlobRecord.from_row(r) for r in rows]
    
    def record_placement(self, repo_id: str, backend: str, target_path: str) -> None:
        """Record that `target_path` now holds hardlinks for `repo_id`, so a
        later remove can find and delete it."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO placements (repo_id, backend, target_path, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target_path) DO UPDATE SET
                    repo_id    = excluded.repo_id,
                    backend    = excluded.backend,
                    created_at = excluded.created_at
                """,
                (repo_id, backend, target_path, _now()),
            )

    def list_placements_for_repo(self, repo_id: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT target_path FROM placements WHERE repo_id = ?", (repo_id,)
            ).fetchall()
            return [r["target_path"] for r in rows]

    def delete_placements_for_repo(self, repo_id: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM placements WHERE repo_id = ?", (repo_id,))
            return cursor.rowcount
