from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
from types import TracebackType


class LockBusyError(RuntimeError):
    """Raised when another backup process already holds the exclusive lock."""


class FileLock:
    """Non-blocking exclusive flock guard preventing overlapping backup runs."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise LockBusyError(f"Another backup run is active (lock: {self.lock_path})") from exc

        os.ftruncate(fd, 0)
        payload = f"pid={os.getpid()} acquired_at={datetime.now(timezone.utc).isoformat()}\n"
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
