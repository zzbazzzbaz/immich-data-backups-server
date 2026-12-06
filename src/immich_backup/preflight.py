from __future__ import annotations

from pathlib import Path


class PreflightError(RuntimeError):
    """Raised when external storage sentinels or state directory checks fail."""


REQUIRED_SENTINELS: tuple[str, ...] = (
    ".immich-volume",
    "library/.immich",
    "upload/.immich",
    "profile/.immich",
    "backups/.immich",
)


def run_preflight_checks(immich_data_dir: Path, state_dir: Path) -> None:
    """Verify the external Immich volume is mounted with intact sentinels and state_dir is writable."""
    if not immich_data_dir.exists() or not immich_data_dir.is_dir():
        raise PreflightError(
            f"Immich data directory does not exist or is not mounted: {immich_data_dir}"
        )

    missing = [rel for rel in REQUIRED_SENTINELS if not (immich_data_dir / rel).is_file()]
    if missing:
        raise PreflightError(
            f"Immich volume sentinel check failed in {immich_data_dir}; missing: {', '.join(missing)}"
        )

    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise PreflightError(f"State directory is not writable ({state_dir}): {exc}") from exc
