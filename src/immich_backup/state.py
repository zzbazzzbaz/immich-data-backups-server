from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from pydantic import BaseModel, ConfigDict


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MediaRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    rel_path: str
    oss_key: str
    size: int
    mtime_ns: int
    crc64: str | None = None
    etag: str | None = None
    storage_class: str
    uploaded_at: str


class StateStore:
    """SQLite-backed local manifest for uploaded media files, DB snapshots, and run history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS media_files (
                    rel_path        TEXT PRIMARY KEY,
                    oss_key         TEXT NOT NULL,
                    size            INTEGER NOT NULL,
                    mtime_ns        INTEGER NOT NULL,
                    crc64           TEXT,
                    etag            TEXT,
                    storage_class   TEXT NOT NULL,
                    uploaded_at     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS db_backups (
                    backup_filename TEXT PRIMARY KEY,
                    snapshot_date   TEXT NOT NULL,
                    oss_sql_key     TEXT NOT NULL,
                    size            INTEGER NOT NULL,
                    crc64           TEXT NOT NULL,
                    uploaded_at     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS run_history (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    trigger         TEXT NOT NULL,
                    started_at      TEXT NOT NULL,
                    finished_at     TEXT,
                    status          TEXT NOT NULL,
                    media_scanned   INTEGER DEFAULT 0,
                    media_uploaded  INTEGER DEFAULT 0,
                    media_skipped   INTEGER DEFAULT 0,
                    media_failed    INTEGER DEFAULT 0,
                    bytes_uploaded  INTEGER DEFAULT 0,
                    db_uploaded     INTEGER DEFAULT 0,
                    db_pruned       INTEGER DEFAULT 0,
                    error_summary   TEXT
                );

                CREATE TABLE IF NOT EXISTS kv_meta (
                    key             TEXT PRIMARY KEY,
                    value           TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        self._conn.close()

    def count_media_files(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM media_files").fetchone()
        return int(row["cnt"]) if row else 0

    def get_all_media_map(self) -> dict[str, MediaRecord]:
        rows = self._conn.execute(
            "SELECT rel_path, oss_key, size, mtime_ns, crc64, etag, storage_class, uploaded_at FROM media_files"
        ).fetchall()
        return {
            r["rel_path"]: MediaRecord(
                rel_path=r["rel_path"],
                oss_key=r["oss_key"],
                size=int(r["size"]),
                mtime_ns=int(r["mtime_ns"]),
                crc64=r["crc64"],
                etag=r["etag"],
                storage_class=r["storage_class"],
                uploaded_at=r["uploaded_at"],
            )
            for r in rows
        }

    def upsert_media_file(self, record: MediaRecord) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO media_files (
                    rel_path, oss_key, size, mtime_ns, crc64, etag, storage_class, uploaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    oss_key = excluded.oss_key,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    crc64 = excluded.crc64,
                    etag = excluded.etag,
                    storage_class = excluded.storage_class,
                    uploaded_at = excluded.uploaded_at
                """,
                (
                    record.rel_path,
                    record.oss_key,
                    record.size,
                    record.mtime_ns,
                    record.crc64,
                    record.etag,
                    record.storage_class,
                    record.uploaded_at,
                ),
            )

    def update_media_mtime_and_crc(self, rel_path: str, mtime_ns: int, crc64: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE media_files SET mtime_ns = ?, crc64 = ? WHERE rel_path = ?",
                (mtime_ns, crc64, rel_path),
            )

    def bulk_insert_reconciled_media(self, records: Iterable[MediaRecord]) -> int:
        inserted = 0
        with self._conn:
            for rec in records:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO media_files (
                        rel_path, oss_key, size, mtime_ns, crc64, etag, storage_class, uploaded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.rel_path,
                        rec.oss_key,
                        rec.size,
                        rec.mtime_ns,
                        rec.crc64,
                        rec.etag,
                        rec.storage_class,
                        rec.uploaded_at,
                    ),
                )
                inserted += cur.rowcount
        return inserted

    def is_db_backup_uploaded(self, backup_filename: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM db_backups WHERE backup_filename = ?",
            (backup_filename,),
        ).fetchone()
        return row is not None

    def record_db_backup(
        self,
        backup_filename: str,
        snapshot_date: str,
        oss_sql_key: str,
        size: int,
        crc64: str,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO db_backups (
                    backup_filename, snapshot_date, oss_sql_key, size, crc64, uploaded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(backup_filename) DO UPDATE SET
                    snapshot_date = excluded.snapshot_date,
                    oss_sql_key = excluded.oss_sql_key,
                    size = excluded.size,
                    crc64 = excluded.crc64,
                    uploaded_at = excluded.uploaded_at
                """,
                (backup_filename, snapshot_date, oss_sql_key, size, crc64, _utc_now_iso()),
            )

    def start_run(self, trigger: str) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO run_history (trigger, started_at, status) VALUES (?, ?, 'running')",
                (trigger, _utc_now_iso()),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        media_scanned: int = 0,
        media_uploaded: int = 0,
        media_skipped: int = 0,
        media_failed: int = 0,
        bytes_uploaded: int = 0,
        db_uploaded: int = 0,
        db_pruned: int = 0,
        error_summary: str | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE run_history SET
                    finished_at = ?,
                    status = ?,
                    media_scanned = ?,
                    media_uploaded = ?,
                    media_skipped = ?,
                    media_failed = ?,
                    bytes_uploaded = ?,
                    db_uploaded = ?,
                    db_pruned = ?,
                    error_summary = ?
                WHERE id = ?
                """,
                (
                    _utc_now_iso(),
                    status,
                    media_scanned,
                    media_uploaded,
                    media_skipped,
                    media_failed,
                    bytes_uploaded,
                    db_uploaded,
                    db_pruned,
                    error_summary,
                    run_id,
                ),
            )

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO kv_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def summary_stats(self) -> dict[str, object]:
        m_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_bytes FROM media_files"
        ).fetchone()
        db_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM db_backups").fetchone()
        last_run = self._conn.execute(
            "SELECT id, trigger, started_at, finished_at, status, media_scanned, "
            "media_uploaded, media_skipped, media_failed, bytes_uploaded, db_uploaded, "
            "db_pruned, error_summary FROM run_history ORDER BY id DESC LIMIT 1"
        ).fetchone()

        return {
            "tracked_media_files": int(m_row["cnt"]) if m_row else 0,
            "tracked_media_bytes": int(m_row["total_bytes"]) if m_row else 0,
            "tracked_db_backups": int(db_row["cnt"]) if db_row else 0,
            "last_scheduled_date": self.get_meta("last_scheduled_date"),
            "last_run": dict(last_run) if last_run else None,
        }
