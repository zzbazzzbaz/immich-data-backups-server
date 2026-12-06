from __future__ import annotations

from pathlib import Path
import pytest

from immich_backup.config import BackupConfig, ConfigError
from immich_backup.crc64 import compute_bytes_crc64, compute_file_crc64


def test_crc64_ecma182_standard_vector(tmp_path: Path) -> None:
    # Official ECMA-182 / XZ check value for ASCII "123456789" is 0x995DC9BBDF1939FA = 11051210869376104954
    expected = str(0x995DC9BBDF1939FA)
    assert compute_bytes_crc64(b"123456789") == expected
    assert compute_bytes_crc64(b"") == "0"

    sample = tmp_path / "vector.bin"
    payload = b"123456789" * 5000
    sample.write_bytes(payload)
    file_crc, read_len = compute_file_crc64(sample, chunk_size=128)
    assert read_len == len(payload)
    assert file_crc == compute_bytes_crc64(payload)


def test_config_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {
        "OSS_BUCKET": "my-bucket",
        "OSS_ACCESS_KEY_ID": "ak",
        "OSS_ACCESS_KEY_SECRET": "super-secret-value",
    }
    cfg = BackupConfig.from_env(base)
    assert cfg.cron_hour == 3
    assert cfg.cron_minute == 0
    assert cfg.media_storage_class == "DeepColdArchive"
    assert cfg.db_retention_count == 14
    assert "super-secret-value" not in repr(cfg)
    assert cfg.oss_access_key_secret.get_secret_value() == "super-secret-value"

    monkeypatch.setenv("OSS_BUCKET", "env-bucket")
    monkeypatch.setenv("OSS_ACCESS_KEY_ID", "env-ak")
    monkeypatch.setenv("OSS_ACCESS_KEY_SECRET", "env-sk")
    monkeypatch.setenv("BACKUP_CRON_TIME", "03:30")
    env_cfg = BackupConfig.from_env()
    assert env_cfg.oss_bucket == "env-bucket"
    assert (env_cfg.cron_hour, env_cfg.cron_minute) == (3, 30)

    with pytest.raises(ConfigError):
        BackupConfig.from_env({**base, "BACKUP_CRON_TIME": "25:00"})

    with pytest.raises(ConfigError):
        BackupConfig.from_env({**base, "MEDIA_PREFIX": "same", "DB_PREFIX": "same"})

    with pytest.raises(ConfigError):
        BackupConfig.from_env({**base, "OSS_TRAFFIC_LIMIT_KBPS": "50"})  # < 100 KB/s OSS minimum
