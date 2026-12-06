from __future__ import annotations

from datetime import datetime, timezone
import logging

from pydantic import BaseModel

from .config import BackupConfig
from .crc64 import compute_file_crc64
from .oss_client import ObjectAlreadyExistsError, StorageBackend
from .scanner import is_immich_marker, scan_media_source
from .state import MediaRecord, StateStore

logger = logging.getLogger(__name__)


class MediaSyncStats(BaseModel):
    reconciled_from_cloud: int = 0
    scanned: int = 0
    ignored_junk: int = 0
    skipped_quiet: int = 0
    skipped_unchanged: int = 0
    uploaded: int = 0
    adopted_existing: int = 0
    protected_conflicts: int = 0
    failed: int = 0
    bytes_uploaded: int = 0


def is_mutable_metadata_file(rel_path: str) -> bool:
    """Only tiny sidecars (.xmp), .immich markers, and profile avatars may overwrite cloud objects."""
    if is_immich_marker(rel_path):
        return True
    if rel_path.startswith("profile/"):
        return True
    return rel_path.lower().endswith(".xmp")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def reconcile_cloud_media(
    config: BackupConfig,
    state: StateStore,
    oss: StorageBackend,
) -> int:
    """Populate local state.db from OSS ListObjectsV2 without thawing cold objects."""
    prefix = f"{config.media_prefix}/"
    logger.info("Reconciling local state DB from OSS prefix %r ...", prefix)

    now_iso = _utc_now_iso()
    batch: list[MediaRecord] = []
    total_inserted = 0

    for obj in oss.list_objects(prefix):
        if not obj.key.startswith(prefix):
            continue
        rel_path = obj.key[len(prefix):]
        if not rel_path:
            continue
        batch.append(
            MediaRecord(
                rel_path=rel_path,
                oss_key=obj.key,
                size=obj.size,
                mtime_ns=0,
                crc64=obj.crc64,
                etag=obj.etag,
                storage_class=obj.storage_class or config.media_storage_class,
                uploaded_at=now_iso,
            )
        )
        if len(batch) >= 1000:
            total_inserted += state.bulk_insert_reconciled_media(batch)
            batch.clear()

    if batch:
        total_inserted += state.bulk_insert_reconciled_media(batch)

    logger.info("Cloud reconciliation complete: %d media entries added to local state DB", total_inserted)
    return total_inserted


def sync_media(
    config: BackupConfig,
    state: StateStore,
    oss: StorageBackend,
    *,
    now_ts: float | None = None,
) -> MediaSyncStats:
    """Incrementally upload new/mutable media files to OSS DeepColdArchive (append-only)."""
    stats = MediaSyncStats()

    if state.count_media_files() == 0:
        stats.reconciled_from_cloud = reconcile_cloud_media(config, state, oss)

    known_map = state.get_all_media_map()
    scan = scan_media_source(
        config.immich_data_dir,
        quiet_period_seconds=config.quiet_period_seconds,
        now_ts=now_ts,
    )
    stats.scanned = len(scan.files)
    stats.ignored_junk = scan.ignored_junk
    stats.skipped_quiet = scan.skipped_quiet

    logger.info(
        "Media scan complete: %d candidate files (%d junk ignored, %d in quiet period)",
        stats.scanned,
        stats.ignored_junk,
        stats.skipped_quiet,
    )

    for item in scan.files:
        oss_key = f"{config.media_prefix}/{item.rel_path}"
        existing = known_map.get(item.rel_path)

        try:
            if existing is not None:
                if existing.size == item.size and existing.mtime_ns == item.mtime_ns and existing.crc64 is not None:
                    stats.skipped_unchanged += 1
                    continue

                local_crc, read_bytes = compute_file_crc64(item.abs_path)
                if read_bytes != item.size:
                    logger.warning(
                        "Skipping %s: file size changed during read (%d -> %d); will retry next cycle",
                        item.rel_path,
                        item.size,
                        read_bytes,
                    )
                    stats.skipped_quiet += 1
                    continue

                if existing.crc64 is None and existing.size == item.size:
                    remote_meta = oss.head_object(oss_key)
                    if remote_meta is not None and remote_meta.size == item.size and remote_meta.crc64 == local_crc:
                        state.update_media_mtime_and_crc(item.rel_path, item.mtime_ns, local_crc)
                        stats.skipped_unchanged += 1
                        continue

                if existing.crc64 == local_crc and existing.size == item.size:
                    state.update_media_mtime_and_crc(item.rel_path, item.mtime_ns, local_crc)
                    stats.skipped_unchanged += 1
                    continue

                if not is_mutable_metadata_file(item.rel_path):
                    logger.warning(
                        "Bit-rot / overwrite protection triggered for immutable media %s "
                        "(local size=%d crc=%s vs cloud size=%d crc=%s); skipping overwrite",
                        item.rel_path,
                        item.size,
                        local_crc,
                        existing.size,
                        existing.crc64,
                    )
                    stats.protected_conflicts += 1
                    continue

                up_res = oss.upload_file(
                    local_path=item.abs_path,
                    key=oss_key,
                    storage_class=config.media_storage_class,
                    forbid_overwrite=False,
                    expected_crc64=local_crc,
                    expected_size=item.size,
                )
                state.upsert_media_file(
                    MediaRecord(
                        rel_path=item.rel_path,
                        oss_key=oss_key,
                        size=item.size,
                        mtime_ns=item.mtime_ns,
                        crc64=up_res.crc64,
                        etag=up_res.etag,
                        storage_class=config.media_storage_class,
                        uploaded_at=_utc_now_iso(),
                    )
                )
                stats.uploaded += 1
                stats.bytes_uploaded += item.size
                continue

            local_crc, read_bytes = compute_file_crc64(item.abs_path)
            if read_bytes != item.size:
                logger.warning(
                    "Skipping %s: file size changed during read (%d -> %d); will retry next cycle",
                    item.rel_path,
                    item.size,
                    read_bytes,
                )
                stats.skipped_quiet += 1
                continue

            try:
                up_res = oss.upload_file(
                    local_path=item.abs_path,
                    key=oss_key,
                    storage_class=config.media_storage_class,
                    forbid_overwrite=True,
                    expected_crc64=local_crc,
                    expected_size=item.size,
                )
                state.upsert_media_file(
                    MediaRecord(
                        rel_path=item.rel_path,
                        oss_key=oss_key,
                        size=item.size,
                        mtime_ns=item.mtime_ns,
                        crc64=up_res.crc64,
                        etag=up_res.etag,
                        storage_class=config.media_storage_class,
                        uploaded_at=_utc_now_iso(),
                    )
                )
                stats.uploaded += 1
                stats.bytes_uploaded += item.size
            except ObjectAlreadyExistsError:
                remote_meta = oss.head_object(oss_key)
                if remote_meta is not None and remote_meta.size == item.size and remote_meta.crc64 == local_crc:
                    state.upsert_media_file(
                        MediaRecord(
                            rel_path=item.rel_path,
                            oss_key=oss_key,
                            size=item.size,
                            mtime_ns=item.mtime_ns,
                            crc64=local_crc,
                            etag=remote_meta.etag,
                            storage_class=remote_meta.storage_class or config.media_storage_class,
                            uploaded_at=_utc_now_iso(),
                        )
                    )
                    stats.adopted_existing += 1
                    logger.info("Adopted already-uploaded cloud object into state DB: %s", item.rel_path)
                else:
                    logger.warning(
                        "Cloud object %s already exists with different metadata (remote=%s vs local size=%d crc=%s); "
                        "skipping overwrite",
                        oss_key,
                        remote_meta,
                        item.size,
                        local_crc,
                    )
                    stats.protected_conflicts += 1

        except Exception as exc:  # noqa: BLE001
            stats.failed += 1
            logger.error("Failed processing media file %s: %s", item.rel_path, exc)

    logger.info(
        "Media sync summary: uploaded=%d (%d bytes), skipped_unchanged=%d, adopted=%d, "
        "protected_conflicts=%d, failed=%d",
        stats.uploaded,
        stats.bytes_uploaded,
        stats.skipped_unchanged,
        stats.adopted_existing,
        stats.protected_conflicts,
        stats.failed,
    )
    return stats
