from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .config import BackupConfig
from .db_sync import DbSyncStats, sync_database_and_config
from .lock import FileLock, LockBusyError
from .media_sync import MediaSyncStats, sync_media
from .oss_client import StorageBackend
from .preflight import run_preflight_checks
from .state import StateStore

logger = logging.getLogger(__name__)

RunStatus = Literal["success", "partial_failure", "failed", "skipped_locked"]


class BackupRunReport(BaseModel):
    trigger: str
    status: RunStatus
    started_at: str
    finished_at: str
    media: MediaSyncStats | None = None
    database: DbSyncStats | None = None
    error_summary: str | None = None


def _write_atomic_report(path: Path, report: BackupRunReport) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(path)


def touch_heartbeat(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    hb = state_dir / "heartbeat"
    hb.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")


def run_backup_cycle(
    config: BackupConfig,
    oss: StorageBackend,
    *,
    trigger: str = "manual",
    now_ts: float | None = None,
) -> BackupRunReport:
    """Execute a complete guarded backup cycle (lock -> preflight -> media -> db -> report)."""
    started_at = datetime.now(timezone.utc).isoformat()
    lock_path = config.state_dir / "backup.lock"

    try:
        lock = FileLock(lock_path)
        lock.acquire()
    except LockBusyError as exc:
        logger.warning("Skipping %s backup cycle: %s", trigger, exc)
        return BackupRunReport(
            trigger=trigger,
            status="skipped_locked",
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).isoformat(),
            error_summary=str(exc),
        )

    state: StateStore | None = None
    run_id: int | None = None
    media_stats = MediaSyncStats()
    db_stats = DbSyncStats()
    errors: list[str] = []

    try:
        run_preflight_checks(config.immich_data_dir, config.state_dir)
        state = StateStore(config.state_dir / "state.db")
        run_id = state.start_run(trigger)

        logger.info("=== Starting Immich backup cycle (trigger=%s) ===", trigger)

        try:
            media_stats = sync_media(config, state, oss, now_ts=now_ts)
            if media_stats.failed > 0:
                errors.append(f"media_failed={media_stats.failed}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Media sync stage aborted with error")
            errors.append(f"media_stage: {exc}")

        try:
            db_stats = sync_database_and_config(config, state, oss, now_ts=now_ts)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Database sync stage failed")
            errors.append(f"db_stage: {exc}")

        if not errors:
            status: RunStatus = "success"
        elif media_stats.uploaded > 0 or db_stats.sql_uploaded:
            status = "partial_failure"
        else:
            status = "failed"

        error_summary = "; ".join(errors) if errors else None
        total_bytes = media_stats.bytes_uploaded + db_stats.bytes_uploaded

        state.finish_run(
            run_id,
            status=status,
            media_scanned=media_stats.scanned,
            media_uploaded=media_stats.uploaded,
            media_skipped=media_stats.skipped_unchanged,
            media_failed=media_stats.failed,
            bytes_uploaded=total_bytes,
            db_uploaded=1 if db_stats.sql_uploaded else 0,
            db_pruned=db_stats.pruned_snapshots,
            error_summary=error_summary,
        )

        report = BackupRunReport(
            trigger=trigger,
            status=status,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).isoformat(),
            media=media_stats,
            database=db_stats,
            error_summary=error_summary,
        )
        _write_atomic_report(config.state_dir / "last_run.json", report)
        touch_heartbeat(config.state_dir)

        logger.info("=== Backup cycle finished with status=%s ===", status)
        return report

    except Exception as exc:  # noqa: BLE001
        logger.exception("Backup preflight or initialization failed")
        error_summary = str(exc)
        if state is not None and run_id is not None:
            state.finish_run(run_id, status="failed", error_summary=error_summary)
        report = BackupRunReport(
            trigger=trigger,
            status="failed",
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).isoformat(),
            error_summary=error_summary,
        )
        if config.state_dir.exists():
            try:
                _write_atomic_report(config.state_dir / "last_run.json", report)
            except OSError:
                pass
        return report

    finally:
        if state is not None:
            state.close()
        lock.release()
