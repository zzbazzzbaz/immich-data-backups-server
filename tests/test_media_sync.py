from __future__ import annotations

import os

from immich_backup.config import BackupConfig
from immich_backup.media_sync import sync_media
from immich_backup.state import StateStore
from tests.conftest import FakeOssBackend, write_aged_file


def test_incremental_sync_append_only_and_bitrot_protection(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, oss, base_ts = immich_env
    d = cfg.immich_data_dir
    state = StateStore(cfg.state_dir / "state.db")

    photo = write_aged_file(d / "library/admin/img1.jpg", b"original-jpeg-data", age_seconds=900, base_ts=base_ts)
    xmp = write_aged_file(d / "library/admin/img1.jpg.xmp", b"<xmp>v1</xmp>", age_seconds=900, base_ts=base_ts)

    # Cycle 1: uploads markers + photo + xmp
    s1 = sync_media(cfg, state, oss, now_ts=base_ts)
    assert s1.uploaded == 6  # .immich-volume + 3 .immich + img1.jpg + img1.jpg.xmp
    assert oss.objects["media/library/admin/img1.jpg"].data == b"original-jpeg-data"
    oss.upload_calls.clear()
    oss.head_calls.clear()

    # Cycle 2: nothing changed -> 0 uploads, 0 HeadObject calls
    s2 = sync_media(cfg, state, oss, now_ts=base_ts + 3600)
    assert s2.uploaded == 0
    assert s2.skipped_unchanged == 6
    assert oss.upload_calls == []
    assert oss.head_calls == []

    # Cycle 3: mtime touched on img1.jpg WITHOUT content change -> CRC64 matches -> 0 uploads
    os.utime(photo, (base_ts - 400, base_ts - 400))
    s3 = sync_media(cfg, state, oss, now_ts=base_ts + 3600)
    assert s3.uploaded == 0
    assert oss.upload_calls == []

    # Cycle 4: XMP edited (mutable) AND img1.jpg corrupted locally (immutable bit-rot protection!)
    write_aged_file(xmp, b"<xmp>v2-updated</xmp>", age_seconds=400, base_ts=base_ts)
    write_aged_file(photo, b"corrupted-disk-sector", age_seconds=400, base_ts=base_ts)
    s4 = sync_media(cfg, state, oss, now_ts=base_ts + 3600)
    assert s4.uploaded == 1
    assert s4.protected_conflicts == 1
    assert oss.objects["media/library/admin/img1.jpg.xmp"].data == b"<xmp>v2-updated</xmp>"
    # Cloud original photo MUST remain untouched!
    assert oss.objects["media/library/admin/img1.jpg"].data == b"original-jpeg-data"

    # Cycle 5: Local file deleted -> strict append-only (cloud object NOT deleted)
    photo.unlink()
    s5 = sync_media(cfg, state, oss, now_ts=base_ts + 7200)
    assert s5.uploaded == 0
    assert "media/library/admin/img1.jpg" in oss.objects
    assert oss.delete_calls == []
    state.close()


def test_empty_state_bootstrap_reconcile_and_tier3_adopt(
    immich_env: tuple[BackupConfig, FakeOssBackend, float],
) -> None:
    cfg, oss, base_ts = immich_env
    d = cfg.immich_data_dir

    # Local disk has 2 photos; OSS already has photo_a in DeepColdArchive, while state.db is brand new/empty
    write_aged_file(d / "library/admin/photo_a.jpg", b"existing-cloud-photo", age_seconds=900, base_ts=base_ts)
    write_aged_file(d / "library/admin/photo_b.jpg", b"brand-new-photo", age_seconds=900, base_ts=base_ts)
    oss.seed_object("media/library/admin/photo_a.jpg", b"existing-cloud-photo")

    state = StateStore(cfg.state_dir / "state.db")
    stats = sync_media(cfg, state, oss, now_ts=base_ts)

    # photo_a reconciled from ListObjectsV2 + verified via HeadObject without re-uploading!
    assert stats.reconciled_from_cloud == 1
    assert "media/library/admin/photo_a.jpg" not in oss.upload_calls
    assert "media/library/admin/photo_b.jpg" in oss.upload_calls

    # Test Tier 3: object exists on OSS without being in state.db (when state.db is non-empty)
    write_aged_file(d / "library/admin/photo_c.jpg", b"preexisting-c", age_seconds=900, base_ts=base_ts)
    oss.seed_object("media/library/admin/photo_c.jpg", b"preexisting-c")
    oss.upload_calls.clear()

    stats2 = sync_media(cfg, state, oss, now_ts=base_ts + 600)
    assert stats2.adopted_existing == 1
    assert stats2.uploaded == 0
    assert oss.upload_calls == []
    state.close()
