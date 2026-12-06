from __future__ import annotations

from collections.abc import Iterator
import logging
from pathlib import Path
import time
from typing import Protocol
import warnings

from pydantic import BaseModel, ConfigDict

warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"^oss2(\.|$)")
import oss2  # noqa: E402

from .config import BackupConfig  # noqa: E402

logger = logging.getLogger(__name__)


class OssStorageError(RuntimeError):
    """Base error for OSS storage operations."""


class ObjectAlreadyExistsError(OssStorageError):
    """Raised when x-oss-forbid-overwrite rejects overwriting an existing object."""


class IntegrityMismatchError(OssStorageError):
    """Raised when remote CRC64 does not match local CRC64."""


class RemoteObjectMeta(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    size: int
    etag: str | None = None
    crc64: str | None = None
    storage_class: str | None = None


class UploadResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    etag: str | None = None
    crc64: str


class StorageBackend(Protocol):
    def check_connectivity(self) -> None: ...
    def list_objects(self, prefix: str) -> Iterator[RemoteObjectMeta]: ...
    def head_object(self, key: str) -> RemoteObjectMeta | None: ...
    def upload_file(
        self,
        *,
        local_path: Path,
        key: str,
        storage_class: str,
        forbid_overwrite: bool,
        expected_crc64: str,
        expected_size: int,
    ) -> UploadResult: ...
    def delete_object(self, key: str) -> None: ...


def _header_ci(headers: dict[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for k, v in headers.items():
        if k.lower() == target_lower:
            return v
    return None


def _strip_etag(etag: str | None) -> str | None:
    if etag is None:
        return None
    return etag.strip().strip('"')


class OssStorageClient:
    """Production Aliyun OSS storage adapter wrapping oss2 with CRC64 verification and retries."""

    def __init__(self, config: BackupConfig) -> None:
        self._cfg = config
        self._checkpoint_dir = config.state_dir / "checkpoints"
        self._checkpoint_dir.mkdir(parents=True, exist_ok=True)

        auth = oss2.Auth(
            config.oss_access_key_id,
            config.oss_access_key_secret.get_secret_value(),
        )
        self._bucket = oss2.Bucket(
            auth,
            config.oss_endpoint,
            config.oss_bucket,
            connect_timeout=30,
            enable_crc=True,
        )

    def check_connectivity(self) -> None:
        try:
            self._bucket.list_objects_v2(prefix=f"{self._cfg.db_prefix}/", max_keys=1)
        except oss2.exceptions.OssError as exc:
            raise OssStorageError(f"Failed to connect to OSS bucket {self._cfg.oss_bucket!r}: {exc}") from exc

    def list_objects(self, prefix: str) -> Iterator[RemoteObjectMeta]:
        continuation_token = ""
        while True:
            try:
                res = self._bucket.list_objects_v2(
                    prefix=prefix,
                    continuation_token=continuation_token,
                    max_keys=1000,
                )
            except oss2.exceptions.OssError as exc:
                raise OssStorageError(f"ListObjectsV2 failed for prefix={prefix!r}: {exc}") from exc

            for obj in res.object_list:
                if obj.key.endswith("/"):
                    continue
                yield RemoteObjectMeta(
                    key=obj.key,
                    size=int(obj.size),
                    etag=_strip_etag(getattr(obj, "etag", None)),
                    crc64=None,
                    storage_class=getattr(obj, "storage_class", None),
                )

            if not res.is_truncated:
                break
            continuation_token = res.next_continuation_token

    def head_object(self, key: str) -> RemoteObjectMeta | None:
        try:
            res = self._bucket.head_object(key)
        except oss2.exceptions.NoSuchKey:
            return None
        except oss2.exceptions.ServerError as exc:
            if exc.status == 404:
                return None
            raise OssStorageError(f"HeadObject failed for key={key!r}: {exc}") from exc
        except oss2.exceptions.OssError as exc:
            raise OssStorageError(f"HeadObject failed for key={key!r}: {exc}") from exc

        headers = dict(res.headers or {})
        crc_str = _header_ci(headers, "x-oss-hash-crc64ecma")
        if crc_str is None and getattr(res, "crc", None) is not None:
            crc_str = str(res.crc)

        content_len = res.content_length
        if content_len is None:
            raw_len = _header_ci(headers, "content-length")
            content_len = int(raw_len) if raw_len is not None else 0

        return RemoteObjectMeta(
            key=key,
            size=int(content_len),
            etag=_strip_etag(getattr(res, "etag", None) or _header_ci(headers, "etag")),
            crc64=crc_str,
            storage_class=_header_ci(headers, "x-oss-storage-class"),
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
        headers: dict[str, str] = {"x-oss-storage-class": storage_class}
        if forbid_overwrite:
            headers["x-oss-forbid-overwrite"] = "true"
        if self._cfg.oss_traffic_limit_bits_per_sec > 0:
            headers["x-oss-traffic-limit"] = str(self._cfg.oss_traffic_limit_bits_per_sec)

        last_exc: Exception | None = None
        max_attempts = self._cfg.upload_max_retries

        for attempt in range(1, max_attempts + 1):
            try:
                if expected_size < self._cfg.multipart_threshold_bytes:
                    res = self._bucket.put_object_from_file(key, str(local_path), headers=headers)
                else:
                    store = oss2.ResumableStore(root=str(self._checkpoint_dir))
                    res = oss2.resumable_upload(
                        self._bucket,
                        key,
                        str(local_path),
                        store=store,
                        headers=headers,
                        multipart_threshold=self._cfg.multipart_threshold_bytes,
                        part_size=self._cfg.multipart_part_size_bytes,
                        num_threads=2,
                    )

                remote_crc: str | None = None
                if getattr(res, "crc", None) is not None:
                    remote_crc = str(res.crc)
                elif getattr(res, "headers", None):
                    remote_crc = _header_ci(dict(res.headers), "x-oss-hash-crc64ecma")

                etag = _strip_etag(getattr(res, "etag", None))
                if remote_crc is None:
                    meta = self.head_object(key)
                    if meta is not None:
                        remote_crc = meta.crc64
                        etag = etag or meta.etag

                if remote_crc != expected_crc64:
                    raise IntegrityMismatchError(
                        f"CRC64 mismatch for {key}: local={expected_crc64}, remote={remote_crc}"
                    )

                return UploadResult(key=key, etag=etag, crc64=remote_crc)

            except oss2.exceptions.ServerError as exc:
                if exc.code == "FileAlreadyExists" or (exc.status == 409 and "FileAlreadyExists" in str(exc)):
                    raise ObjectAlreadyExistsError(f"Object already exists on OSS: {key}") from exc
                if exc.status in {401, 403}:
                    raise OssStorageError(f"OSS permission denied uploading {key}: {exc}") from exc
                last_exc = exc
            except (oss2.exceptions.OssError, IntegrityMismatchError, OSError) as exc:
                last_exc = exc

            if attempt < max_attempts:
                backoff = min(2 ** attempt, 15)
                logger.warning(
                    "Upload attempt %d/%d failed for %s (%s); retrying in %ds",
                    attempt,
                    max_attempts,
                    key,
                    last_exc,
                    backoff,
                )
                time.sleep(backoff)

        raise OssStorageError(
            f"Upload failed after {max_attempts} attempts for {key}: {last_exc}"
        ) from last_exc

    def delete_object(self, key: str) -> None:
        try:
            self._bucket.delete_object(key)
        except oss2.exceptions.OssError as exc:
            raise OssStorageError(f"DeleteObject failed for {key!r}: {exc}") from exc
