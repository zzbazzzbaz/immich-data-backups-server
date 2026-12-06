from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sys

from .config import BackupConfig, ConfigError
from .crc64 import is_c_extension_enabled
from .media_sync import reconcile_cloud_media
from .oss_client import OssStorageClient
from .preflight import run_preflight_checks
from .runner import run_backup_cycle
from .scheduler import run_daemon
from .state import StateStore


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )


def _cmd_healthcheck(state_dir: Path, max_age_seconds: int = 86400) -> int:
    hb = state_dir / "heartbeat"
    if not hb.is_file():
        print(f"unhealthy: heartbeat missing at {hb}", file=sys.stderr)
        return 1
    age = datetime.now(timezone.utc).timestamp() - hb.stat().st_mtime
    if age > max_age_seconds:
        print(f"unhealthy: heartbeat stale ({age:.0f}s > {max_age_seconds}s)", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="immich-backup", description="Immich OSS Cold Backup Service")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("daemon", help="Run daily scheduled daemon (default)")
    sub.add_parser("run-once", help="Execute a single backup cycle immediately")
    sub.add_parser("reconcile", help="Sync cloud media object index into local state DB")
    sub.add_parser("status", help="Show local state DB statistics and last run summary")
    sub.add_parser("check", help="Verify volume sentinels, C-CRC64 acceleration, and OSS connectivity")
    sub.add_parser("healthcheck", help="Container liveness probe")

    args = parser.parse_args(argv)
    cmd = args.command or "daemon"

    try:
        config = BackupConfig.from_env()
    except ConfigError as exc:
        logging.error("Configuration error: %s", exc)
        return 1

    if cmd == "healthcheck":
        return _cmd_healthcheck(config.state_dir)

    if cmd == "status":
        state = StateStore(config.state_dir / "state.db")
        try:
            summary = state.summary_stats()
        finally:
            state.close()
        last_run_file = config.state_dir / "last_run.json"
        if last_run_file.is_file():
            summary["last_run_detail"] = json.loads(last_run_file.read_text(encoding="utf-8"))
        summary["crc64_c_extension"] = is_c_extension_enabled()
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    oss = OssStorageClient(config)

    if cmd == "check":
        run_preflight_checks(config.immich_data_dir, config.state_dir)
        oss.check_connectivity()
        info = {
            "status": "ok",
            "bucket": config.oss_bucket,
            "endpoint": config.oss_endpoint,
            "media_storage_class": config.media_storage_class,
            "db_retention_count": config.db_retention_count,
            "crc64_c_extension": is_c_extension_enabled(),
            "immich_compose_present": config.immich_compose_file.is_file(),
        }
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0

    if cmd == "reconcile":
        run_preflight_checks(config.immich_data_dir, config.state_dir)
        state = StateStore(config.state_dir / "state.db")
        try:
            inserted = reconcile_cloud_media(config, state, oss)
            print(json.dumps({"reconciled_inserted": inserted, "total_tracked": state.count_media_files()}))
        finally:
            state.close()
        return 0

    if cmd == "run-once":
        report = run_backup_cycle(config, oss, trigger="manual")
        if report.status == "success":
            return 0
        if report.status == "skipped_locked":
            return 2
        return 1

    return run_daemon(config, oss)


if __name__ == "__main__":
    raise SystemExit(main())
