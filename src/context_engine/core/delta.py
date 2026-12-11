"""Delta detection for the ongoing-cadence pipeline.

A file is *new* iff its sha256 is in NEITHER the provenance INDEX NOR the set of
``sources[].sha256`` link-backs cited by existing hot artifacts. The second set
is load-bearing: ``promote()`` logs the inbox artifact as ``src_abs``, never the
source it was distilled from, so distilled-from sources are absent from the INDEX
and would otherwise be re-flagged as new on the first run.
"""
from __future__ import annotations

import os
import sqlite3

from ..utils.frontmatter import parse_frontmatter
from ..utils.hashing import DEFAULT_SKIP_DIRS as _HASH_SKIP_DIRS
from ..utils.hashing import _excluded, dir_excluded, sha256_file

DEFAULT_SKIP_DIRS = set(_HASH_SKIP_DIRS)


def index_shas(db: str) -> set[str]:
    """Return the UPPERCASE sha256 set recorded in the provenance INDEX."""
    if not os.path.exists(db):
        return set()
    conn = sqlite3.connect(db)
    try:
        # Exclude pure-removal ops from the seen-set: a `delete` only removed a
        # redundant COPY, so its sha (identical to the surviving canonical's)
        # must not suppress curation of that canonical. Only curation/preservation
        # ops mark content as seen. (Older indexes without an `op` column fall
        # back to all rows.)
        try:
            rows = conn.execute(
                "SELECT sha256 FROM files WHERE op IS NULL OR op != 'delete'"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute("SELECT sha256 FROM files").fetchall()
    finally:
        conn.close()
    return {str(r[0]).upper() for r in rows if r[0]}


def _frontmatter(text: str) -> dict:
    res = parse_frontmatter(text)
    return res.data if (res.has_frontmatter and res.valid) else {}


def hot_source_shas(hot_root: str) -> set[str]:
    """UPPERCASE set of every ``sources[].sha256`` cited under hot_root (skips _inbox)."""
    shas: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(hot_root):
        dirnames[:] = [d for d in dirnames if d != "_inbox"]
        for name in filenames:
            if not name.lower().endswith(".md"):
                continue
            with open(os.path.join(dirpath, name), "r",
                      encoding="utf-8", errors="replace") as fh:
                fm = _frontmatter(fh.read())
            for s in (fm.get("sources") or []):
                if isinstance(s, dict) and s.get("sha256"):
                    shas.add(str(s["sha256"]).upper())
    return shas


def new_files(
    live_roots: list[str],
    db: str,
    hot_root: str,
    *,
    skip_dirs: set[str] | None = None,
    exclude_globs: list[str] | None = None,
    org_root: str | None = None,
) -> list[dict]:
    """Return ``[{path, sha256, size}]`` for ``*.md`` whose sha256 is unseen.

    seen-set = ``index_shas(db) | hot_source_shas(hot_root)``. Cadence-seen ledger
    entries are folded in via ``index_shas`` once the manifests are replayed into
    the INDEX. Prunes excluded directories before descending and filters ``*.md``
    before hashing.
    """
    skip = set(skip_dirs) if skip_dirs is not None else set(DEFAULT_SKIP_DIRS)
    excludes = list(exclude_globs or [])
    org_abs = os.path.abspath(org_root) if org_root else None
    seen = index_shas(db) | hot_source_shas(hot_root)
    out: list[dict] = []
    batch: set[str] = set()
    for root in live_roots:
        root_abs = os.path.abspath(root)
        for dirpath, dirnames, filenames in os.walk(root_abs):
            rel_dir_base = os.path.relpath(dirpath, root_abs).replace(os.sep, "/")
            kept_dirs: list[str] = []
            for d in dirnames:
                if d in skip:
                    continue
                rel_sub = d if rel_dir_base == "." else f"{rel_dir_base}/{d}"
                if dir_excluded(rel_sub, excludes):
                    continue
                if org_abs is not None:
                    sub_full = os.path.join(dirpath, d)
                    try:
                        if os.path.commonpath([sub_full, org_abs]) == org_abs:
                            rel_org_sub = os.path.relpath(sub_full, org_abs).replace(os.sep, "/")
                            if dir_excluded(rel_org_sub, excludes):
                                continue
                    except ValueError:
                        pass
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                if not name.lower().endswith(".md"):
                    continue
                path = os.path.join(dirpath, name)
                rel_file = name if rel_dir_base == "." else f"{rel_dir_base}/{name}"
                if excludes:
                    if _excluded(rel_file, excludes):
                        continue
                    if org_abs is not None:
                        try:
                            if os.path.commonpath([path, org_abs]) == org_abs:
                                rel_org = os.path.relpath(path, org_abs).replace(os.sep, "/")
                                if _excluded(rel_org, excludes):
                                    continue
                        except ValueError:
                            pass
                try:
                    sha = sha256_file(path)
                except OSError:
                    continue
                if sha in seen or sha in batch:
                    continue
                batch.add(sha)
                out.append({"path": path, "sha256": sha,
                            "size": os.path.getsize(path)})
    return out
