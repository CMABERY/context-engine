"""Content hashing + duplicate scan. Stdlib only.

``sha256`` is the engine's primary source-link authority: provenance manifests,
delta seen-sets, gate link-backs, and dedup decisions all key on it, never on
filenames. Digests are returned UPPERCASE hex so old- and new-style records
join case-insensitively.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
from collections.abc import Iterable

_READ_CHUNK = 1 << 20  # 1 MiB
DEFAULT_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "_provenance",
})


def sha256_file(path: str) -> str:
    """Return the UPPERCASE hex sha256 of the file at ``path`` (streamed)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(_READ_CHUNK), b""):
            h.update(block)
    return h.hexdigest().upper()


def sha256_bytes(data: bytes) -> str:
    """Return the UPPERCASE hex sha256 of an in-memory byte string."""
    return hashlib.sha256(data).hexdigest().upper()


def sha256_text(text: str) -> str:
    """Return the UPPERCASE hex sha256 of ``text`` encoded as UTF-8."""
    return sha256_bytes(text.encode("utf-8"))


def _excluded(rel_posix: str, exclude_globs: list[str]) -> bool:
    for pat in exclude_globs:
        if fnmatch.fnmatch(rel_posix, pat):
            return True
        # ``**/X/**``-style patterns must also exclude X at the tree root, where
        # the leading "**/" has zero path segments to bind to (fnmatch would
        # otherwise miss a top-level ".venv/lib.py" for pattern "**/.venv/**").
        if pat.startswith("**/") and fnmatch.fnmatch(rel_posix, pat[3:]):
            return True
    return False


def dir_excluded(rel_dir_posix: str, exclude_globs: list[str]) -> bool:
    """Return True iff the directory at ``rel_dir_posix`` should be pruned before descending.

    Matches default skipped directory names (``.git``, ``.venv``, ``node_modules``,
    ``__pycache__``, ``_provenance``) and directory-scoped ``exclude_globs`` such
    as ``**/.venv/**``, ``Archives/**``, ``skip_dir/``, or ``skip_dir/*``.
    """
    norm = rel_dir_posix.strip("/")
    if not norm or norm == ".":
        return False
    base = norm.rsplit("/", 1)[-1]
    if base in DEFAULT_SKIP_DIRS:
        return True
    for pat in exclude_globs:
        p = pat.strip()
        if not p:
            continue
        if p.endswith("/**") or p.endswith("/*"):
            dir_pat = p.rsplit("/", 1)[0]
            if fnmatch.fnmatch(norm, dir_pat):
                return True
            if dir_pat.startswith("**/") and fnmatch.fnmatch(norm, dir_pat[3:]):
                return True
        elif p.endswith("/"):
            dir_pat = p.rstrip("/")
            if fnmatch.fnmatch(norm, dir_pat):
                return True
            if dir_pat.startswith("**/") and fnmatch.fnmatch(norm, dir_pat[3:]):
                return True
        elif "/" not in p and "*" not in p and "?" not in p and "[" not in p:
            if base == p:
                return True
        if fnmatch.fnmatch(norm + "/", p):
            return True
        if p.startswith("**/") and fnmatch.fnmatch(norm + "/", p[3:]):
            return True
    return False


def scan(
    root: str,
    exclude_globs: list[str] | None = None,
    *,
    extensions: Iterable[str] | None = None,
) -> dict[str, list[str]]:
    """Walk ``root``, pruning excluded directories and pre-filtering extensions before hashing.

    Returns ``{sha256_upper: sorted_abs_paths}``.
    ``exclude_globs`` are fnmatch'd against paths relative to ``root`` with
    forward slashes (e.g. ``"**/.venv/**"``, ``"_provenance/**"``).
    ``extensions`` (if provided) restricts hashing to filenames ending with one
    of the case-insensitive extensions (e.g. ``(".md",)``).
    """
    exclude_globs = list(exclude_globs or [])
    exts = (
        tuple(e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions)
        if extensions is not None
        else None
    )
    buckets: dict[str, list[str]] = {}
    root_abs = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root_abs):
        rel_dir_base = os.path.relpath(dirpath, root_abs).replace(os.sep, "/")
        kept_dirs: list[str] = []
        for d in dirnames:
            rel_sub = d if rel_dir_base == "." else f"{rel_dir_base}/{d}"
            if not dir_excluded(rel_sub, exclude_globs):
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in filenames:
            if exts is not None and not name.lower().endswith(exts):
                continue
            full = os.path.join(dirpath, name)
            rel = name if rel_dir_base == "." else f"{rel_dir_base}/{name}"
            if _excluded(rel, exclude_globs):
                continue
            try:
                digest = sha256_file(full)
            except (OSError, PermissionError):
                continue
            buckets.setdefault(digest, []).append(full)
    for digest in buckets:
        buckets[digest].sort()
    return buckets
