"""Shared read-only SQLite, Windows-safe atomic replacement, and atomic file I/O helpers.

Used across :mod:`context_engine.adapters.local_sqlite`,
:mod:`context_engine.core.provenance`, :mod:`context_engine.core.findings`,
:mod:`context_engine.core.feedback`, and :mod:`context_engine.core.supersede`.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from urllib.parse import quote

SQLITE_MAGIC = b"SQLite format 3\x00"


def is_sqlite(path: str) -> bool:
    """Return True if ``path`` begins with the 16-byte SQLite3 header magic."""
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def sqlite_ro_uri(path: str, *, immutable: bool = False) -> str:
    """Build a cross-platform SQLite ``file:...`` read-only URI."""
    abs_p = os.path.abspath(path).replace("\\", "/")
    if not abs_p.startswith("/"):
        abs_p = "/" + abs_p
    encoded = quote(abs_p, safe="/:")
    suffix = "&immutable=1" if immutable else ""
    return f"file:{encoded}?mode=ro{suffix}"


def open_readonly(db_path: str, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    """Open ``db_path`` strictly read-only with ``busy_timeout >= 5000`` and ``query_only=ON``.

    Falls back to ``immutable=1`` when reading a WAL-mode database inside a
    read-only directory where sidecar ``-shm`` creation is forbidden.
    """
    effective_ms = max(int(busy_timeout_ms), 5000)
    timeout_s = effective_ms / 1000.0
    try:
        conn = sqlite3.connect(
            sqlite_ro_uri(db_path, immutable=False),
            uri=True,
            timeout=timeout_s,
        )
        conn.execute(f"PRAGMA busy_timeout = {effective_ms}")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn_imm = sqlite3.connect(
            sqlite_ro_uri(db_path, immutable=True),
            uri=True,
            timeout=timeout_s,
        )
        conn_imm.execute(f"PRAGMA busy_timeout = {effective_ms}")
        conn_imm.execute("PRAGMA query_only = ON")
        return conn_imm


def atomic_replace_sqlite(src: str, dst: str, busy_timeout_ms: int = 5000) -> None:
    """Atomically replace SQLite file ``dst`` with ``src``.

    Uses :func:`os.replace` on POSIX and uncontended Windows paths. On Windows,
    if concurrent readers hold ``dst`` open so NTFS refuses ``os.replace``,
    falls back to SQLite's transactional :meth:`sqlite3.Connection.backup`
    under ``PRAGMA busy_timeout`` so active readers never stall or error.
    """
    effective_ms = max(int(busy_timeout_ms), 5000)
    for attempt in range(3):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt < 2:
                time.sleep(0.01 * (attempt + 1))
                continue
            if os.name != "nt" or not os.path.exists(dst):
                raise
            timeout_s = effective_ms / 1000.0
            src_conn = sqlite3.connect(
                sqlite_ro_uri(src, immutable=False), uri=True, timeout=timeout_s
            )
            dst_conn = sqlite3.connect(dst, timeout=timeout_s)
            try:
                dst_conn.execute(f"PRAGMA busy_timeout = {effective_ms}")
                src_conn.backup(dst_conn)
                dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst_conn.execute("PRAGMA journal_mode = DELETE")
            finally:
                dst_conn.close()
                src_conn.close()
            return


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` via a sibling temp file + ``os.replace``."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ce-tmp-", dir=parent)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, abs_path)
        replaced = True
    finally:
        if not replaced and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
