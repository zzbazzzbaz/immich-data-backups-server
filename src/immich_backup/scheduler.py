from __future__ import annotations

from datetime import datetime
import logging
import signal
import threading
from types import FrameType

from .config import BackupConfig
from .oss_client import StorageBackend
from .runner import run_backup_cycle, touch_heartbeat
from .state import StateStore

logger = logging.getLogger(__name__)


def should_trigger_today(
    now_local: datetime,
    cron_hour: int,
    cron_minute: int,
    last_scheduled_date: str | None,
) -> bool:
    """Return True if wall-clock has reached today's HH:MM slot and today hasn't run yet."""
    today_str = now_local.strftime("%Y-%m-%d")
    if last_scheduled_date == today_str:
        return False
    target = now_local.replace(hour=cron_hour, minute=cron_minute, second=0, microsecond=0)
    return now_local >= target


def run_daemon(config: BackupConfig, oss: StorageBackend) -> int:
    """Timezone-aware wall-clock scheduler immune to container VM sleep drift."""
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: FrameType | None) -> None:
        logger.info("Received signal %d; stopping scheduler gracefully...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info(
        "Immich backup daemon started: schedule=%02d:%02d (%s), bucket=%s, media_class=%s, db_retention=%d",
        config.cron_hour,
        config.cron_minute,
        config.tz_name,
        config.oss_bucket,
        config.media_storage_class,
        config.db_retention_count,
    )

    # Initialize scheduling cursor so starting the container at 17:30 does NOT unexpectedly
    # treat today's 03:00 as missed unless RUN_ON_STARTUP=true is explicitly set.
    state = StateStore(config.state_dir / "state.db")
    try:
        now_init = datetime.now(config.tz_info)
        target_today = now_init.replace(
            hour=config.cron_hour, minute=config.cron_minute, second=0, microsecond=0
        )
        if state.get_meta("last_scheduled_date") is None and now_init >= target_today:
            state.set_meta("last_scheduled_date", now_init.strftime("%Y-%m-%d"))
    finally:
        state.close()

    touch_heartbeat(config.state_dir)

    if config.run_on_startup and not stop_event.is_set():
        run_backup_cycle(config, oss, trigger="startup")

    while not stop_event.is_set():
        touch_heartbeat(config.state_dir)
        now_local = datetime.now(config.tz_info)

        state = StateStore(config.state_dir / "state.db")
        try:
            last_date = state.get_meta("last_scheduled_date")
            due = should_trigger_today(now_local, config.cron_hour, config.cron_minute, last_date)
            if due:
                state.set_meta("last_scheduled_date", now_local.strftime("%Y-%m-%d"))
        finally:
            state.close()

        if due and not stop_event.is_set():
            run_backup_cycle(config, oss, trigger="scheduled")

        stop_event.wait(timeout=20.0)

    logger.info("Immich backup daemon exited cleanly.")
    return 0
