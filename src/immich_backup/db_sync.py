from __future__ import annotations

from datetime import datetime
import gzip
import logging
from pathlib import Path
import re
import time
import zlib

from pydantic import BaseModel

from .config import BackupConfig
from .crc64 import compute_file_crc64
from .oss_client import StorageBackend
from .state import StateStore

logger = logging.getLogger(__name__)

_BACKUP_NAME_RE = re.compile(r"^immich-db-backup-(\d{4})(\d{2})(\d{2})T\d{6}.*\.sql\.gz$")
_DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")


class DatabaseBackupError(RuntimeError):
    """Raised when no valid local Immich DB dump can be verified or uploaded."""


class DbSyncStats(BaseModel):
    selected_file: str | None = None
    snapshot_date: str | None = None
    sql_uploaded: bool = False
    compose_uploaded: bool = False
    pruned_snapshots: int = 0
    pruned_objects: int = 0
    bytes_uploaded: int = 0


def verify_gzip_integrity(path: Path, chunk_size: int = 1024 * 1024) -> None:
    """Decompress the entire .gz stream in chunks to verify header, payload, CRC32, and ISIZE."""
    try:
        with gzip.open(path, "rb") as gz:
            while gz.read(chunk_size):
                pass
    except (gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise DatabaseBackupError(f"Gzip integrity verification failed for {path.name}: {exc}") from exc


def _extract_snapshot_date(path: Path, mtime: float, cfg: BackupConfig) -> str:
    match = _BACKUP_NAME_RE.match(path.name)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    dt = datetime.fromtimestamp(mtime, tz=cfg.tz_info)
    return dt.strftime("%Y-%m-%d")


def find_latest_valid_db_backup(
    config: BackupConfig,
    *,
    now_ts: float | None = None,
) -> tuple[Path, int, str]:
    """Select and validate the newest Immich automatic .sql.gz dump."""
    backups_dir = config.immich_data_dir / "backups"
    if not backups_dir.is_dir():
        raise DatabaseBackupError(f"Immich backups directory missing: {backups_dir}")

    candidates = sorted(
        (p for p in backups_dir.glob("immich-db-backup-*.sql.gz") if p.is_file() and not p.is_symlink()),
        key=lambda p: (p.name, p.stat().st_mtime_ns),
        reverse=True,
    )
    if not candidates:
        raise DatabaseBackupError(f"No immich-db-backup-*.sql.gz files found in {backups_dir}")

    latest = candidates[0]
    st = latest.stat()
    current_ts = time.time() if now_ts is None else now_ts
    age_hours = (current_ts - st.st_mtime) / 3600.0

    if age_hours > config.db_max_age_hours:
        raise DatabaseBackupError(
            f"Latest DB backup {latest.name} is stale ({age_hours:.1f}h old > max {config.db_max_age_hours}h)"
        )

    if st.st_size < config.db_min_size_bytes:
        raise DatabaseBackupError(
            f"Latest DB backup {latest.name} is suspiciously small "
            f"({st.st_size} bytes < min {config.db_min_size_bytes} bytes)"
        )

    verify_gzip_integrity(latest)
    snapshot_date = _extract_snapshot_date(latest, st.st_mtime, config)
    return latest, st.st_size, snapshot_date


def _prune_old_db_snapshots(
    config: BackupConfig,
    oss: StorageBackend,
    protected_date: str,
) -> tuple[int, int]:
    """Keep the newest N valid snapshot date directories under db-backups/; delete older ones."""
    prefix = f"{config.db_prefix}/"
    objects_by_date: dict[str, list[str]] = {}
    valid_sql_dates: set[str] = set()

    for obj in oss.list_objects(prefix):
        if not obj.key.startswith(prefix):
            continue
        rel = obj.key[len(prefix):]
        parts = rel.split("/", 1)
        if len(parts) != 2:
            continue
        date_dir, filename = parts[0], parts[1]
        if not _DATE_DIR_RE.match(date_dir):
            continue
        objects_by_date.setdefault(date_dir, []).append(obj.key)
        if filename.endswith(".sql.gz"):
            valid_sql_dates.add(date_dir)

    if len(valid_sql_dates) <= config.db_retention_count:
        return 0, 0

    sorted_valid = sorted(valid_sql_dates)
    keep_dates = set(sorted_valid[-config.db_retention_count:])
    keep_dates.add(protected_date)

    oldest_kept = min(keep_dates)
    pruned_snapshots = 0
    pruned_objects = 0

    for date_dir in sorted(objects_by_date.keys()):
        if date_dir in keep_dates or date_dir >= oldest_kept:
            continue
        keys = objects_by_date[date_dir]
        logger.info("Pruning expired DB snapshot directory %s/%s (%d objects)", config.db_prefix, date_dir, len(keys))
        for key in keys:
            oss.delete_object(key)
            pruned_objects += 1
        pruned_snapshots += 1

    return pruned_snapshots, pruned_objects


def sync_database_and_config(
    config: BackupConfig,
    state: StateStore,
    oss: StorageBackend,
    *,
    now_ts: float | None = None,
) -> DbSyncStats:
    """Validate & upload the latest DB backup + docker-compose.yml (Standard), then prune old snapshots."""
    stats = DbSyncStats()
    latest_path, sql_size, snapshot_date = find_latest_valid_db_backup(config, now_ts=now_ts)
    stats.selected_file = latest_path.name
    stats.snapshot_date = snapshot_date

    oss_sql_key = f"{config.db_prefix}/{snapshot_date}/{latest_path.name}"

    if state.is_db_backup_uploaded(latest_path.name):
        remote_sql = oss.head_object(oss_sql_key)
        if remote_sql is not None and remote_sql.size == sql_size:
            logger.info("DB backup %s already verified on OSS (%s)", latest_path.name, oss_sql_key)
        else:
            logger.warning("DB backup %s missing on OSS despite local record; re-uploading", latest_path.name)
            sql_crc, _ = compute_file_crc64(latest_path)
            oss.upload_file(
                local_path=latest_path,
                key=oss_sql_key,
                storage_class="Standard",
                forbid_overwrite=False,
                expected_crc64=sql_crc,
                expected_size=sql_size,
            )
            state.record_db_backup(latest_path.name, snapshot_date, oss_sql_key, sql_size, sql_crc)
            stats.sql_uploaded = True
            stats.bytes_uploaded += sql_size
    else:
        sql_crc, read_size = compute_file_crc64(latest_path)
        if read_size != sql_size:
            raise DatabaseBackupError(f"DB backup {latest_path.name} size changed during read")

        oss.upload_file(
            local_path=latest_path,
            key=oss_sql_key,
            storage_class="Standard",
            forbid_overwrite=False,
            expected_crc64=sql_crc,
            expected_size=sql_size,
        )
        state.record_db_backup(latest_path.name, snapshot_date, oss_sql_key, sql_size, sql_crc)
        stats.sql_uploaded = True
        stats.bytes_uploaded += sql_size
        logger.info("Uploaded DB backup %s -> %s (%d bytes)", latest_path.name, oss_sql_key, sql_size)

    if config.immich_compose_file.is_file():
        compose_key = f"{config.db_prefix}/{snapshot_date}/docker-compose.yml"
        compose_crc, compose_size = compute_file_crc64(config.immich_compose_file)
        existing_compose = oss.head_object(compose_key)
        if existing_compose is None or existing_compose.crc64 != compose_crc:
            oss.upload_file(
                local_path=config.immich_compose_file,
                key=compose_key,
                storage_class="Standard",
                forbid_overwrite=False,
                expected_crc64=compose_crc,
                expected_size=compose_size,
            )
            stats.compose_uploaded = True
            stats.bytes_uploaded += compose_size
            logger.info("Uploaded docker-compose.yml -> %s", compose_key)
    else:
        logger.warning("Immich compose file not found at %s; skipping compose archive", config.immich_compose_file)

    pruned_dirs, pruned_objs = _prune_old_db_snapshots(config, oss, protected_date=snapshot_date)
    stats.pruned_snapshots = pruned_dirs
    stats.pruned_objects = pruned_objs

    return stats
