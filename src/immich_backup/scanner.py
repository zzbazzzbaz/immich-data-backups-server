from __future__ import annotations

import os
from pathlib import Path
import time

from pydantic import BaseModel, ConfigDict, Field

IGNORED_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        ".Spotlight-V100",
        ".Trashes",
        ".fseventsd",
        ".TemporaryItems",
    }
)
IGNORED_SUFFIXES: tuple[str, ...] = (".tmp", ".part")
MEDIA_SUBDIRS: tuple[str, ...] = ("library", "upload", "profile")


class ScannedFile(BaseModel):
    model_config = ConfigDict(frozen=True)

    rel_path: str
    abs_path: Path
    size: int
    mtime_ns: int


class ScanResult(BaseModel):
    files: list[ScannedFile] = Field(default_factory=list)
    ignored_junk: int = 0
    skipped_quiet: int = 0


def is_ignored_name(name: str) -> bool:
    if name in IGNORED_EXACT_NAMES:
        return True
    if name.startswith("._"):
        return True
    lower = name.lower()
    return any(lower.endswith(suf) for suf in IGNORED_SUFFIXES)


def is_immich_marker(rel_path: str) -> bool:
    return rel_path == ".immich-volume" or rel_path == ".immich" or rel_path.endswith("/.immich")


def scan_media_source(
    immich_data_dir: Path,
    quiet_period_seconds: int = 300,
    now_ts: float | None = None,
) -> ScanResult:
    """Scan .immich-volume and library/, upload/, profile/ deterministically."""
    current_ts = time.time() if now_ts is None else now_ts
    quiet_ns = quiet_period_seconds * 1_000_000_000
    current_ns = int(current_ts * 1_000_000_000)

    result = ScanResult()

    root_marker = immich_data_dir / ".immich-volume"
    if root_marker.is_file() and not root_marker.is_symlink():
        st = root_marker.stat()
        result.files.append(
            ScannedFile(
                rel_path=".immich-volume",
                abs_path=root_marker,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
            )
        )

    for subdir in MEDIA_SUBDIRS:
        base_dir = immich_data_dir / subdir
        if not base_dir.is_dir():
            continue

        for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if is_ignored_name(dname):
                    result.ignored_junk += 1
                    continue
                full_d = Path(dirpath) / dname
                if full_d.is_symlink():
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if is_ignored_name(fname):
                    result.ignored_junk += 1
                    continue
                abs_path = Path(dirpath) / fname
                if abs_path.is_symlink():
                    continue
                try:
                    st = abs_path.stat()
                except FileNotFoundError:
                    continue

                rel_path = abs_path.relative_to(immich_data_dir).as_posix()
                if (
                    quiet_ns > 0
                    and not is_immich_marker(rel_path)
                    and (current_ns - st.st_mtime_ns) < quiet_ns
                ):
                    result.skipped_quiet += 1
                    continue

                result.files.append(
                    ScannedFile(
                        rel_path=rel_path,
                        abs_path=abs_path,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                    )
                )

    return result
