from __future__ import annotations

from collections.abc import Iterator
import gzip
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict
import pytest

from immich_backup.config import BackupConfig
from immich_backup.crc64 import compute_bytes_crc64
from immich_backup.oss_client import (
    IntegrityMismatchError,
    ObjectAlreadyExistsError,
    RemoteObjectMeta,
    UploadResult,
)


class StoredObject(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    data: bytes
    storage_class: str
    crc64: str
    etag: str


class FakeOssBackend:
    """In-memory OSS backend emulating DeepColdArchive metadata, forbid-overwrite, and CRC64."""

    def __init__(self) -> None:
        self.objects: dict[str, StoredObject] = {}
        self.upload_calls: list[str] = []
        self.head_calls: list[str] = []
        self.delete_calls: list[str] = []

    def seed_object(self, key: str, data: bytes, storage_class: str = "DeepColdArchive") -> StoredObject:
        crc = compute_bytes_crc64(data)
        obj = StoredObject(
            key=key,
            data=data,
            storage_class=storage_class,
            crc64=crc,
            etag=f"etag-{crc}",
        )
        self.objects[key] = obj
        return obj

    def check_connectivity(self) -> None:
        return None

    def list_objects(self, prefix: str) -> Iterator[RemoteObjectMeta]:
        for key in sorted(self.objects.keys()):
            if key.startswith(prefix):
                obj = self.objects[key]
                # Note: Like real OSS ListObjectsV2, crc64 is None in list results!
                yield RemoteObjectMeta(
                    key=obj.key,
                    size=len(obj.data),
                    etag=obj.etag,
                    crc64=None,
                    storage_class=obj.storage_class,
                )

    def head_object(self, key: str) -> RemoteObjectMeta | None:
        self.head_calls.append(key)
        obj = self.objects.get(key)
        if obj is None:
            return None
        return RemoteObjectMeta(
            key=obj.key,
            size=len(obj.data),
            etag=obj.etag,
            crc64=obj.crc64,
            storage_class=obj.storage_class,
        )

    def upload_file(
        self,
        *,
        local_path: Path,
        key: str,
        storage_class: str,
        forbid_overwrite: bool,
        expected_crc64: str,
        expected_size: int,
    ) -> UploadResult:
        if forbid_overwrite and key in self.objects:
            raise ObjectAlreadyExistsError(key)

        raw = local_path.read_bytes()
        actual_crc = compute_bytes_crc64(raw)
        if actual_crc != expected_crc64 or len(raw) != expected_size:
            raise IntegrityMismatchError(f"Mismatch on {key}")

        self.upload_calls.append(key)
        stored = self.seed_object(key, raw, storage_class=storage_class)
        return UploadResult(key=key, etag=stored.etag, crc64=stored.crc64)

    def delete_object(self, key: str) -> None:
        self.delete_calls.append(key)
        self.objects.pop(key, None)


def write_aged_file(path: Path, content: bytes, age_seconds: float = 3600.0, base_ts: float = 1_800_000_000.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    mtime = base_ts - age_seconds
    os.utime(path, (mtime, mtime))
    return path


def write_valid_gzip_sql(path: Path, sql_text: str, age_seconds: float = 3600.0, base_ts: float = 1_800_000_000.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as gz:
        gz.write(sql_text.encode("utf-8"))
    mtime = base_ts - age_seconds
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture()
def immich_env(tmp_path: Path) -> tuple[BackupConfig, FakeOssBackend, float]:
    base_ts = 1_800_000_000.0
    data_dir = tmp_path / "immich-data"
    state_dir = tmp_path / "state"
    compose_file = tmp_path / "docker-compose.yml"

    write_aged_file(data_dir / ".immich-volume", b"", base_ts=base_ts)
    for sub in ("library", "upload", "profile", "backups", "thumbs", "encoded-video"):
        write_aged_file(data_dir / sub / ".immich", b"immich-marker", base_ts=base_ts)

    write_aged_file(compose_file, b"name: immich\nservices:\n  immich-server: {}\n", base_ts=base_ts)

    cfg = BackupConfig.from_env(
        {
            "OSS_ENDPOINT": "https://oss-cn-hangzhou.aliyuncs.com",
            "OSS_REGION": "cn-hangzhou",
            "OSS_BUCKET": "unit-test-bucket",
            "OSS_ACCESS_KEY_ID": "test-ak",
            "OSS_ACCESS_KEY_SECRET": "test-sk",
            "IMMICH_DATA_DIR": str(data_dir),
            "IMMICH_COMPOSE_FILE": str(compose_file),
            "STATE_DIR": str(state_dir),
            "TZ": "Asia/Shanghai",
            "BACKUP_CRON_TIME": "03:00",
            "DB_MIN_SIZE_BYTES": "32",
            "DB_RETENTION_COUNT": "14",
            "QUIET_PERIOD_SECONDS": "300",
        }
    )
    return cfg, FakeOssBackend(), base_ts
