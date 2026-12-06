from __future__ import annotations

import pytest

from immich_backup.config import BackupConfig
from immich_backup.preflight import PreflightError, run_preflight_checks
from immich_backup.scanner import scan_media_source
from tests.conftest import FakeOssBackend, write_aged_file


def test_preflight_detects_missing_sentinel(immich_env: tuple[BackupConfig, FakeOssBackend, float]) -> None:
    cfg, _, _ = immich_env
    run_preflight_checks(cfg.immich_data_dir, cfg.state_dir)

    (cfg.immich_data_dir / ".immich-volume").unlink()
    with pytest.raises(PreflightError, match=".immich-volume"):
        run_preflight_checks(cfg.immich_data_dir, cfg.state_dir)


def test_scanner_filters_junk_derivatives_and_quiet_period(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, _, base_ts = immich_env
    d = cfg.immich_data_dir

    # Valid aged media files
    write_aged_file(d / "library/admin/2026/photo1.jpg", b"jpeg-bytes", age_seconds=600, base_ts=base_ts)
    write_aged_file(d / "library/admin/2026/photo1.jpg.xmp", b"xmp-bytes", age_seconds=600, base_ts=base_ts)
    write_aged_file(d / "upload/u1/clip.mov", b"mov-bytes", age_seconds=600, base_ts=base_ts)

    # macOS junk & temp files (must be ignored)
    write_aged_file(d / "library/.DS_Store", b"junk", age_seconds=600, base_ts=base_ts)
    write_aged_file(d / "library/admin/2026/._photo1.jpg", b"appledouble", age_seconds=600, base_ts=base_ts)
    write_aged_file(d / "upload/u1/inprogress.mp4.part", b"partial", age_seconds=600, base_ts=base_ts)

    # Derivative folders (must never be scanned)
    write_aged_file(d / "thumbs/admin/thumb.webp", b"thumb", age_seconds=600, base_ts=base_ts)
    write_aged_file(d / "encoded-video/admin/transcoded.mp4", b"vid", age_seconds=600, base_ts=base_ts)

    # Freshly modified file inside 5-minute quiet window (must be skipped this cycle)
    write_aged_file(d / "upload/u1/still_uploading.mov", b"writing", age_seconds=60, base_ts=base_ts)

    res = scan_media_source(d, quiet_period_seconds=300, now_ts=base_ts)
    rels = [f.rel_path for f in res.files]

    assert "library/admin/2026/photo1.jpg" in rels
    assert "library/admin/2026/photo1.jpg.xmp" in rels
    assert "upload/u1/clip.mov" in rels
    assert ".immich-volume" in rels
    assert "library/.immich" in rels

    assert not any(".DS_Store" in r or "._" in r or ".part" in r for r in rels)
    assert not any(r.startswith("thumbs/") or r.startswith("encoded-video/") for r in rels)
    assert "upload/u1/still_uploading.mov" not in rels
    assert res.ignored_junk == 3
    assert res.skipped_quiet == 1
