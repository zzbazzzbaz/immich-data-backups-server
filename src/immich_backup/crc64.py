from __future__ import annotations

from pathlib import Path
import crcmod

# ECMA-182 reflected polynomial (CRC-64/XZ), identical to Aliyun OSS x-oss-hash-crc64ecma
_CRC64_POLY = 0x142F0E1EBA9EA3693
_CRC64_XOR_OUT = 0xFFFFFFFFFFFFFFFF
_crc64_func = crcmod.mkCrcFun(_CRC64_POLY, initCrc=0, xorOut=_CRC64_XOR_OUT, rev=True)


def is_c_extension_enabled() -> bool:
    """Return True if crcmod's compiled C extension (_crcfunext) is active."""
    try:
        import crcmod._crcfunext  # noqa: F401
        return True
    except ImportError:
        return False


def compute_bytes_crc64(data: bytes) -> str:
    """Compute unsigned 64-bit decimal CRC64-ECMA string for raw bytes."""
    return str(_crc64_func(data, 0))


def compute_file_crc64(path: Path, chunk_size: int = 1024 * 1024) -> tuple[str, int]:
    """Stream a file in fixed-size chunks and return (crc64_decimal_str, total_bytes_read)."""
    crc = 0
    total_bytes = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            crc = _crc64_func(chunk, crc)
            total_bytes += len(chunk)
    return str(crc), total_bytes
