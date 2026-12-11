"""Cross-platform non-blocking exclusive corpus lock for mutating runs.

Serializes concurrent mutating ``cadence --apply`` / ``baseline --apply``
invocations on the same corpus (``REQ-REL-02A``). Read-only and dry-run commands
never acquire or create lock files (``REQ-IF-01``).
"""
from __future__ import annotations

import os
from types import TracebackType
from typing import IO, Optional

from .manifests import now_utc

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]


class CorpusLockError(RuntimeError):
    """Raised when another mutating run already holds the exclusive corpus lock."""


class CorpusLock:
    """Exclusive non-blocking file lock scoped to a corpus directory.

    Uses ``fcntl.flock(LOCK_EX | LOCK_NB)`` on POSIX and ``msvcrt.locking(LK_NBLCK)``
    on Windows, so both multi-process and same-process concurrent acquisitions
    contend deterministically without stale-lock wedging after process crashes.
    """

    def __init__(self, lock_path: str) -> None:
        self.lock_path = os.path.abspath(lock_path)
        self._fh: Optional[IO[bytes]] = None

    def acquire(self) -> None:
        if self._fh is not None:
            return
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            if _fcntl is not None:
                try:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                except OSError as exc:
                    raise CorpusLockError(
                        f"corpus lock is held by another mutating run: {self.lock_path}"
                    ) from exc
            elif _msvcrt is not None:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b" ")
                    fh.flush()
                fh.seek(0)
                try:
                    _msvcrt.locking(fh.fileno(), _msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise CorpusLockError(
                        f"corpus lock is held by another mutating run: {self.lock_path}"
                    ) from exc
            fh.seek(0)
            fh.truncate(0)
            fh.write(f"pid={os.getpid()} acquired_at={now_utc()}\n".encode("utf-8"))
            fh.flush()
            self._fh = fh
        except BaseException:
            fh.close()
            raise

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            if _fcntl is not None:
                try:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass
            elif _msvcrt is not None:
                try:
                    fh.seek(0)
                    _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            fh.close()

    def __enter__(self) -> "CorpusLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self.release()


def lock_path_for(manifests_dir: Optional[str], org_root: Optional[str] = None) -> str:
    """Return the canonical lock-file path for a configured corpus."""
    base = manifests_dir or org_root
    if not base:
        raise CorpusLockError("cannot derive corpus lock path without manifests_dir or org_root")
    return os.path.join(os.path.abspath(base), ".cadence.lock")
