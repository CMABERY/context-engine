"""Derived provenance INDEX: a rebuildable sqlite projection of the manifests.

Table ``files(sha256 TEXT, path TEXT, current INTEGER, tier TEXT)``. ``sha256``
is stored UPPERCASE so old- and new-style records join. The manifests directory
is walked RECURSIVELY so nested staging manifests are replayed alongside
top-level ones. The INDEX is **disposable** — manifests are the truth; rebuild
freely.

``tier`` is assigned by config-driven ``tier_rules`` (ordered ``(substring,
tier)`` pairs), not by any hard-coded corpus layout, so the same code serves any
hot/cold topology.
"""
from __future__ import annotations

import glob
import json
import os
import sqlite3
import tempfile

from ..utils.hashing import sha256_file
from ..utils.paths import to_local, to_posix_mount
from ..utils.sqlite_io import atomic_replace_sqlite as _atomic_replace_sqlite
from ..utils.sqlite_io import is_sqlite as _is_sqlite
from ..utils.sqlite_io import open_readonly as _open_readonly


def tier_for(path: str, tier_rules: list[tuple[str, str]] | None) -> str:
    """Classify ``path`` into a tier via ordered substring rules (first match).

    Matching is case-insensitive against the POSIX-normalized path so a rule
    written as ``"/corpus/_hot/"`` matches both ``C:\\corpus\\_hot\\x`` and
    ``/mnt/c/corpus/_hot/x``. Returns ``"live"`` when no rule matches.
    """
    if not tier_rules:
        return "live"
    hay = to_posix_mount(path).lower()
    for needle, tier in tier_rules:
        n = to_posix_mount(needle).lower()
        if n and n in hay:
            return tier
    return "live"


def build(manifests_dir: str, out_db: str,
          tier_rules: list[tuple[str, str]] | None = None) -> None:
    """Replay all ``*.jsonl`` under ``manifests_dir`` (RECURSIVE) into ``out_db``.

    Always produces a valid (possibly empty) ``files`` table so downstream
    ``resolve()`` never hits a 'no such table' error on a first run.

    The index is built into a temporary file and then atomically moved into
    place, so an interrupted build never leaves a half-written index and a
    pre-existing index is replaced in one step. As a safety net against
    misconfiguration, this refuses to overwrite a non-empty path that is **not**
    a SQLite database (so pointing ``index_db`` at a real file can't destroy it).
    """
    out_db_abs = os.path.abspath(out_db)
    if (os.path.exists(out_db_abs) and os.path.getsize(out_db_abs) > 0
            and not _is_sqlite(out_db_abs)):
        raise ValueError(
            f"refusing to overwrite a non-sqlite file at the index path: "
            f"{out_db}. Point index_db at a dedicated database location.")
    out_dir = os.path.dirname(out_db_abs)
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_db = tempfile.mkstemp(prefix=".index-", suffix=".sqlite.tmp", dir=out_dir)
    os.close(fd)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(tmp_db, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(
            "CREATE TABLE files (sha256 TEXT, path TEXT, current INTEGER, "
            "tier TEXT, op TEXT)"
        )
        conn.execute("CREATE INDEX idx_sha ON files(sha256)")
        rows = []
        disk_sha_cache: dict[str, str | None] = {}
        if os.path.isdir(manifests_dir):
            pattern = os.path.join(manifests_dir, "**", "*.jsonl")
            for mf in sorted(glob.glob(pattern, recursive=True)):
                with open(mf, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        sha = (rec.get("sha256") or "").upper()
                        if not sha or sha.startswith("WITHHELD"):
                            continue
                        op = rec.get("op")
                        for key in ("dst_abs", "src_abs"):
                            p = rec.get(key)
                            if not p:
                                continue
                            local_p = to_local(p)
                            if local_p not in disk_sha_cache:
                                if os.path.isfile(local_p):
                                    try:
                                        disk_sha_cache[local_p] = sha256_file(local_p)
                                    except OSError:
                                        disk_sha_cache[local_p] = None
                                else:
                                    disk_sha_cache[local_p] = None
                            disk_sha = disk_sha_cache[local_p]
                            is_current = 1 if (disk_sha is not None and disk_sha == sha) else 0
                            rows.append((sha, p, is_current, tier_for(p, tier_rules), op))
        conn.executemany("INSERT INTO files VALUES (?,?,?,?,?)", rows)
        conn.commit()
        conn.close()
        conn = None
        # Atomically replace any existing index (Windows-safe under concurrent readers).
        _atomic_replace_sqlite(tmp_db, out_db_abs, busy_timeout_ms=5000)
    finally:
        if conn is not None:
            conn.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            cand = tmp_db + suffix
            if os.path.exists(cand):
                try:
                    os.unlink(cand)
                except OSError:
                    pass

def resolve(db: str, sha256: str) -> dict:
    """Return ``{sha256, paths, path, current, tier}`` (case-insensitive lookup).

    Strictly read-only (``REQ-IF-04``): never creates or modifies ``db``.
    """
    sha = sha256.upper()
    if not db or not os.path.isfile(db):
        return {"sha256": sha, "paths": [], "path": None,
                "current": False, "tier": None}
    conn = _open_readonly(db)
    try:
        cur = conn.execute(
            "SELECT path, current, tier FROM files WHERE sha256=? "
            "ORDER BY current DESC, path",
            (sha,),
        )
        recs = cur.fetchall()
    finally:
        conn.close()
    if not recs:
        return {"sha256": sha, "paths": [], "path": None,
                "current": False, "tier": None}
    paths = [r[0] for r in recs]
    return {
        "sha256": sha,
        "paths": paths,
        "path": paths[0],
        "current": bool(recs[0][1]),
        "tier": recs[0][2],
    }


def dangling_report(db: str, artifact_paths: list[str]) -> list[dict]:
    """Flag dangling=True for each artifact source-path with no live file.

    Non-dangling if it currently exists OR a current-tier INDEX record shares its
    basename (recoverable by sha256 cross-join).
    """
    conn: sqlite3.Connection | None = _open_readonly(db) if (db and os.path.isfile(db)) else None
    report = []
    try:
        for ap in artifact_paths:
            local = to_local(ap)
            exists = os.path.exists(local)
            recoverable = False
            if not exists and conn is not None:
                base = os.path.basename(local.replace("\\", "/"))
                cur = conn.execute(
                    "SELECT 1 FROM files WHERE current=1 AND path LIKE ? LIMIT 1",
                    ("%" + base + "%",),
                )
                recoverable = cur.fetchone() is not None
            report.append({
                "path": ap,
                "exists": exists,
                "recoverable_by_name": recoverable,
                "dangling": (not exists) and (not recoverable),
            })
    finally:
        if conn is not None:
            conn.close()
    return report
