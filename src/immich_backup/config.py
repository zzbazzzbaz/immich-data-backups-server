from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(ValueError):
    """Raised when environment configuration is missing or invalid."""


_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_OSS_MIN_TRAFFIC_BITS = 819_200        # 100 KiB/s in bits/s
_OSS_MAX_TRAFFIC_BITS = 838_860_800    # 100 MiB/s in bits/s

StorageClassType = Literal["Standard", "IA", "Archive", "ColdArchive", "DeepColdArchive"]


class BackupConfig(BaseSettings):
    """Validated runtime configuration backed by pydantic-settings."""

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    oss_endpoint: str = Field(
        default="https://oss-cn-hangzhou.aliyuncs.com",
        min_length=1,
        validation_alias="OSS_ENDPOINT",
    )
    oss_region: str = Field(
        default="cn-hangzhou",
        min_length=1,
        validation_alias="OSS_REGION",
    )
    oss_bucket: str = Field(
        ...,
        min_length=1,
        validation_alias="OSS_BUCKET",
    )
    oss_access_key_id: str = Field(
        ...,
        min_length=1,
        validation_alias="OSS_ACCESS_KEY_ID",
    )
    oss_access_key_secret: SecretStr = Field(
        ...,
        min_length=1,
        validation_alias="OSS_ACCESS_KEY_SECRET",
    )

    immich_data_dir: Path = Field(
        default=Path("/immich-data"),
        validation_alias="IMMICH_DATA_DIR",
    )
    immich_compose_file: Path = Field(
        default=Path("/immich-config/docker-compose.yml"),
        validation_alias="IMMICH_COMPOSE_FILE",
    )
    state_dir: Path = Field(
        default=Path("/state"),
        validation_alias="STATE_DIR",
    )

    tz_name: str = Field(
        default="Asia/Shanghai",
        validation_alias="TZ",
    )
    backup_cron_time: str = Field(
        default="03:00",
        validation_alias="BACKUP_CRON_TIME",
    )
    run_on_startup: bool = Field(
        default=False,
        validation_alias="RUN_ON_STARTUP",
    )

    media_prefix: str = Field(
        default="media",
        validation_alias="MEDIA_PREFIX",
    )
    media_storage_class: StorageClassType = Field(
        default="DeepColdArchive",
        validation_alias="MEDIA_STORAGE_CLASS",
    )
    db_prefix: str = Field(
        default="db-backups",
        validation_alias="DB_PREFIX",
    )
    db_retention_count: int = Field(
        default=14,
        ge=1,
        validation_alias="DB_RETENTION_COUNT",
    )
    db_max_age_hours: int = Field(
        default=36,
        ge=1,
        validation_alias="DB_MAX_AGE_HOURS",
    )
    db_min_size_bytes: int = Field(
        default=1_048_576,
        ge=1,
        validation_alias="DB_MIN_SIZE_BYTES",
    )

    quiet_period_seconds: int = Field(
        default=300,
        ge=0,
        validation_alias="QUIET_PERIOD_SECONDS",
    )
    multipart_threshold_mb: int = Field(
        default=20,
        ge=1,
        validation_alias="MULTIPART_THRESHOLD_MB",
    )
    multipart_part_size_mb: int = Field(
        default=10,
        ge=1,
        validation_alias="MULTIPART_PART_SIZE_MB",
    )
    oss_traffic_limit_kbps: int = Field(
        default=0,
        ge=0,
        validation_alias="OSS_TRAFFIC_LIMIT_KBPS",
    )
    upload_max_retries: int = Field(
        default=3,
        ge=1,
        validation_alias="UPLOAD_MAX_RETRIES",
    )

    @field_validator("oss_endpoint", "oss_region", "oss_bucket", "oss_access_key_id", mode="before")
    @classmethod
    def _strip_required_str(cls, v: Any) -> Any:
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                raise ValueError("must not be blank")
            return stripped
        return v

    @field_validator("tz_name", mode="before")
    @classmethod
    def _validate_tz(cls, v: Any) -> str:
        tz_str = str(v).strip() if v is not None else "Asia/Shanghai"
        if not tz_str:
            tz_str = "Asia/Shanghai"
        try:
            ZoneInfo(tz_str)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid timezone TZ={tz_str!r}") from exc
        return tz_str

    @field_validator("backup_cron_time")
    @classmethod
    def _validate_cron_time(cls, v: str) -> str:
        cleaned = v.strip()
        if not _TIME_RE.match(cleaned):
            raise ValueError(f"BACKUP_CRON_TIME must match HH:MM (24h), got {v!r}")
        return cleaned

    @field_validator("media_prefix", "db_prefix")
    @classmethod
    def _clean_prefix(cls, v: str) -> str:
        cleaned = v.strip().strip("/")
        if not cleaned:
            raise ValueError("prefix cannot be empty")
        return cleaned

    @field_validator("oss_traffic_limit_kbps")
    @classmethod
    def _validate_traffic_kbps(cls, v: int) -> int:
        if v > 0:
            bits = v * 1024 * 8
            if bits < _OSS_MIN_TRAFFIC_BITS or bits > _OSS_MAX_TRAFFIC_BITS:
                raise ValueError(
                    "OSS_TRAFFIC_LIMIT_KBPS must be 0 (unlimited) or between 100 and 102400 KB/s"
                )
        return v

    @model_validator(mode="after")
    def _check_distinct_prefixes(self) -> "BackupConfig":
        if self.media_prefix == self.db_prefix:
            raise ValueError("MEDIA_PREFIX and DB_PREFIX must be distinct")
        return self

    @property
    def tz_info(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @property
    def cron_hour(self) -> int:
        return int(self.backup_cron_time.split(":")[0])

    @property
    def cron_minute(self) -> int:
        return int(self.backup_cron_time.split(":")[1])

    @property
    def multipart_threshold_bytes(self) -> int:
        return self.multipart_threshold_mb * 1024 * 1024

    @property
    def multipart_part_size_bytes(self) -> int:
        return self.multipart_part_size_mb * 1024 * 1024

    @property
    def oss_traffic_limit_bits_per_sec(self) -> int:
        return self.oss_traffic_limit_kbps * 1024 * 8 if self.oss_traffic_limit_kbps > 0 else 0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "BackupConfig":
        try:
            if env is None:
                return cls()
            filtered = {k: v for k, v in env.items() if v is not None and v != ""}
            return cls.model_validate(filtered)
        except ValidationError as exc:
            raise ConfigError(str(exc)) from exc
