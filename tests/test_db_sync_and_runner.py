from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
import pytest

from immich_backup.config import BackupConfig
from immich_backup.db_sync import DatabaseBackupError, sync_database_and_config
from immich_backup.lock import FileLock
from immich_backup.runner import run_backup_cycle
from immich_backup.scheduler import should_trigger_today
from immich_backup.state import StateStore
from tests.conftest import FakeOssBackend, write_aged_file, write_valid_gzip_sql


def test_db_rejects_corrupted_gzip_without_pruning_existing_snapshots(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, oss, base_ts = immich_env
    state = StateStore(cfg.state_dir / "state.db")

    # Seed 15 historical valid DB snapshots on OSS
    for day in range(1, 16):
        date_str = f"2026-11-{day:02d}"
        oss.seed_object(f"db-backups/{date_str}/immich-db-backup-202611{day:02d}T020000.sql.gz", b"old", "Standard")

    # Write a truncated/corrupted .sql.gz locally
    write_aged_file(
        cfg.immich_data_dir / "backups/immich-db-backup-20261206T020000-v3.3.6.sql.gz",
        b"not-a-valid-gzip-stream-" * 10,
        age_seconds=3600,
        base_ts=base_ts,
    )

    with pytest.raises(DatabaseBackupError, match="Gzip integrity"):
        sync_database_and_config(cfg, state, oss, now_ts=base_ts)

    # Zero historical snapshots may be deleted when today's backup fails!
    assert oss.delete_calls == []
    assert len(oss.objects) == 15
    state.close()


def test_db_upload_and_retention_keeps_latest_14_snapshots(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, oss, base_ts = immich_env
    state = StateStore(cfg.state_dir / "state.db")

    # Seed 15 historical dates from months ago (simulating host powered off for weeks)
    for day in range(1, 16):
        date_str = f"2026-10-{day:02d}"
        oss.seed_object(f"db-backups/{date_str}/immich-db-backup-202610{day:02d}T020000.sql.gz", b"sql", "Standard")
        oss.seed_object(f"db-backups/{date_str}/docker-compose.yml", b"compose", "Standard")

    write_valid_gzip_sql(
        cfg.immich_data_dir / "backups/immich-db-backup-20261206T020000-v3.3.6.sql.gz",
        "-- PostgreSQL dump complete\nSELECT 1;\n" * 5,
        age_seconds=3600,
        base_ts=base_ts,
    )

    res = sync_database_and_config(cfg, state, oss, now_ts=base_ts)
    assert res.sql_uploaded is True
    assert res.compose_uploaded is True
    # Total valid dates became 16 (15 old + 2026-12-06); oldest 2 (Oct 01, Oct 02) pruned, 14 kept!
    assert res.pruned_snapshots == 2
    assert res.pruned_objects == 4
    assert "db-backups/2026-10-01/immich-db-backup-20261001T020000.sql.gz" not in oss.objects
    assert "db-backups/2026-10-02/immich-db-backup-20261002T020000.sql.gz" not in oss.objects
    assert "db-backups/2026-10-03/immich-db-backup-20261003T020000.sql.gz" in oss.objects
    assert "db-backups/2026-12-06/immich-db-backup-20261206T020000-v3.3.6.sql.gz" in oss.objects
    assert "db-backups/2026-12-06/docker-compose.yml" in oss.objects
    state.close()


def test_runner_lock_prevents_concurrent_runs_and_scheduler_trigger(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, oss, base_ts = immich_env
    write_valid_gzip_sql(
        cfg.immich_data_dir / "backups/immich-db-backup-20261206T020000-v3.3.6.sql.gz",
        "SELECT 1;\n" * 10,
        age_seconds=3600,
        base_ts=base_ts,
    )

    with FileLock(cfg.state_dir / "backup.lock"):
        locked_report = run_backup_cycle(cfg, oss, trigger="scheduled", now_ts=base_ts)
        assert locked_report.status == "skipped_locked"

    ok_report = run_backup_cycle(cfg, oss, trigger="scheduled", now_ts=base_ts)
    assert ok_report.status == "success"
    assert (cfg.state_dir / "last_run.json").is_file()

    tz = ZoneInfo("Asia/Shanghai")
    assert should_trigger_today(datetime(2026, 12, 7, 2, 59, tzinfo=tz), 3, 0, "2026-12-06") is False
    assert should_trigger_today(datetime(2026, 12, 7, 3, 0, tzinfo=tz), 3, 0, "2026-12-06") is True
    assert should_trigger_today(datetime(2026, 12, 7, 3, 5, tzinfo=tz), 3, 0, "2026-12-07") is False
