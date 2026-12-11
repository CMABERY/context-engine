"""Near-duplicate detection + merge. Two-stage for tractability.

1. Bucket files by normalized title (O(n) grouping).
2. Within each bucket of >=2, compute pairwise Jaccard similarity on word
   shingles to find near-duplicate clusters (O(bucket^2)).

Files with unique titles are never compared; only files sharing a normalized
title are candidates. The Jaccard threshold is the real gate — false-positive
title collisions are filtered by content similarity. Losers are MOVED (never
deleted) to a cold directory and logged via the manifest.
"""
from __future__ import annotations

import os
import re

from ..models import (
    DEFAULT_EXPORT_PREFIXES,
    DEFAULT_GENERIC_STEMS,
    DEFAULT_NEAR_DUP_THRESHOLD,
)
from ..utils.frontmatter import normalize_newlines, parse_frontmatter
from ._cold_move import (
    execute_safe_cold_move,
    has_any_symlink_ancestor,
    plan_safe_cold_move,
)

# Trailing version marker: " (N)" just before extension or at end of stem.
_VERSION_RE = re.compile(r"\s*\(\d+\)$")
_FENCED_CODE_RE = re.compile(r"```[^\n]*\n.*?```", re.DOTALL)

def _is_generic(filename: str, generic_stems: set[str]) -> bool:
    """Return True if filename's basename stem is a generic name to skip."""
    base = os.path.basename(filename)
    stem, _, _ext = base.rpartition(".")
    if not stem:
        stem = base
    return stem.lower() in generic_stems


def normalize_title(
    filename: str,
    export_prefixes: list[str] | None = None,
    *,
    strip_prefixes: list[str] | None = None,
) -> str:
    """Normalize a filename to a canonical form for title-bucket comparison.

    Strips extension, a trailing ``(N)`` marker, any explicitly configured
    ``strip_prefixes`` (empty by default, ``REQ-GOV-08``), and a leading export
    prefix; lowercases; collapses non-alphanumerics to spaces.
    """
    prefixes = export_prefixes if export_prefixes is not None else DEFAULT_EXPORT_PREFIXES
    custom_prefixes = [str(p).lower() for p in (strip_prefixes or []) if p]
    stem, _, _ext = filename.rpartition(".")
    if not stem:
        stem = filename
    stem = _VERSION_RE.sub("", stem)
    stem = stem.lower()
    for cp in custom_prefixes:
        if stem.startswith(cp) and len(stem) > len(cp):
            stem = stem[len(cp):]
            break
    for prefix in prefixes:
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
            break
    stem = re.sub(r"[^a-z0-9]+", " ", stem)
    return stem.strip()


def shingles(text: str, k: int = 5) -> set[str]:
    """Return set of k-word shingles over whitespace-normalized lowercased tokens.

    Strips YAML frontmatter (LF/CRLF-safe) and fenced code blocks before shingling.
    Empty or short text returns an empty set safely.
    """
    fm = parse_frontmatter(text)
    body = fm.body if (fm.has_frontmatter and fm.valid) else normalize_newlines(text)
    body = _FENCED_CODE_RE.sub("", body)
    tokens = body.lower().split()
    if len(tokens) < k:
        return set()
    return {" ".join(tokens[i: i + k]) for i in range(len(tokens) - k + 1)}

def jaccard(a: set, b: set) -> float:
    """Jaccard similarity |a∩b| / |a∪b|. Returns 0.0 if both sets are empty."""
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


class _UnionFind:
    def __init__(self, n: int):
        self._parent = list(range(n))

    def find(self, x: int) -> int:
        while self._parent[x] != x:
            self._parent[x] = self._parent[self._parent[x]]
            x = self._parent[x]
        return x

    def union(self, x: int, y: int) -> None:
        rx, ry = self.find(x), self.find(y)
        if rx != ry:
            self._parent[ry] = rx


def find_clusters(paths: list[str], threshold: float = DEFAULT_NEAR_DUP_THRESHOLD, *,
                  export_prefixes: list[str] | None = None,
                  generic_stems: list[str] | None = None,
                  strip_prefixes: list[str] | None = None) -> list[list[str]]:
    """Find near-duplicate clusters among ``paths``.

    Returns only clusters with >=2 members, each a sorted list of paths. Files
    with unique normalized titles (or generic basenames) are never compared.
    """
    stems = set(generic_stems if generic_stems is not None else DEFAULT_GENERIC_STEMS)
    buckets: dict[str, list[str]] = {}
    for path in paths:
        if _is_generic(os.path.basename(path), stems):
            continue
        key = normalize_title(
            os.path.basename(path),
            export_prefixes,
            strip_prefixes=strip_prefixes,
        )
        buckets.setdefault(key, []).append(path)

    all_clusters: list[list[str]] = []
    for _key, bucket in buckets.items():
        if len(bucket) < 2:
            continue
        n = len(bucket)
        uf = _UnionFind(n)
        bucket_shingles: list[set[str]] = []
        for path in bucket:
            try:
                text = open(path, encoding="utf-8", errors="ignore").read()
            except OSError:
                text = ""
            bucket_shingles.append(shingles(text))
        for i in range(n):
            for j in range(i + 1, n):
                if jaccard(bucket_shingles[i], bucket_shingles[j]) >= threshold:
                    uf.union(i, j)
        groups: dict[int, list[str]] = {}
        for i, path in enumerate(bucket):
            groups.setdefault(uf.find(i), []).append(path)
        for group in groups.values():
            if len(group) >= 2:
                all_clusters.append(sorted(group))
    return all_clusters


def pick_canonical(
    cluster: list[str],
    *,
    penalize_prefixes: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Choose the keeper from a cluster of near-duplicate paths.

    Preference (ascending sort key, first = best): non-penalized basename (only
    when ``penalize_prefixes`` is explicitly configured, ``REQ-GOV-08``), then
    larger file, then lexicographically smallest path. Returns ``(canonical, losers)``.
    """
    penalized = tuple(str(p).lower() for p in (penalize_prefixes or []) if p)

    def _sort_key(path: str):
        basename = os.path.basename(path).lower()
        is_penalized = 1 if (penalized and basename.startswith(penalized)) else 0
        size = os.path.getsize(path) if os.path.exists(path) else 0
        return (is_penalized, -size, path)

    ordered = sorted(cluster, key=_sort_key)
    return ordered[0], sorted(ordered[1:])

def _scan_md(roots: list[str]) -> list[str]:
    found: list[str] = []
    for root in roots:
        root_abs = os.path.abspath(root)
        for dirpath, _dirs, filenames in os.walk(root_abs):
            for name in filenames:
                if name.lower().endswith(".md"):
                    found.append(os.path.join(dirpath, name))
    return found


def _common_base(paths: list[str]) -> str:
    if not paths:
        return ""
    dirs = [os.path.dirname(os.path.abspath(p)) for p in paths]
    return os.path.commonpath(dirs)


def _matching_root(path: str, roots_abs: list[str], fallback: str) -> str:
    ap = os.path.abspath(path)
    for r in roots_abs:
        try:
            if os.path.commonpath([ap, r]) == r:
                return r
        except ValueError:
            continue
    return fallback


def run(roots: list[str], cold_dir: str, manifest_path: str,
        threshold: float = DEFAULT_NEAR_DUP_THRESHOLD, apply: bool = False, *,
        export_prefixes: list[str] | None = None,
        generic_stems: list[str] | None = None,
        strip_prefixes: list[str] | None = None,
        penalize_prefixes: list[str] | None = None,
        path_style: str = "native") -> list[dict]:
    """Scan roots for ``*.md``, find near-dup clusters, plan (or execute) merges.

    Dry-run (default) returns the plan and writes nothing. Apply moves losers to
    ``cold_dir`` (preserving relative structure, never overwriting existing cold
    files) and logs each via the manifest. NEVER deletes; only moves. Plan entry:
    ``{canonical, losers, dst_map, skipped}``.
    """
    cold_abs = os.path.abspath(cold_dir)
    roots_abs = [os.path.abspath(r) for r in roots]
    all_paths = _scan_md(roots)
    if not all_paths:
        return []
    base = _common_base(all_paths)
    clusters = find_clusters(all_paths, threshold=threshold,
                             export_prefixes=export_prefixes,
                             generic_stems=generic_stems,
                             strip_prefixes=strip_prefixes)
    plan: list[dict] = []
    for cluster in clusters:
        real_members = [
            p for p in cluster
            if not has_any_symlink_ancestor(p, extra_roots=roots_abs)
        ]
        sym_members = [
            p for p in cluster
            if has_any_symlink_ancestor(p, extra_roots=roots_abs)
        ]
        if not real_members:
            # All cluster members are symlinks -> never move any; skip all.
            plan.append({
                "canonical": cluster[0],
                "losers": list(sym_members),
                "dst_map": {},
                "skipped": [
                    {"src": os.path.abspath(p), "reason": "symlink"}
                    for p in sym_members
                ],
            })
            continue
        canonical, real_losers = pick_canonical(
            real_members, penalize_prefixes=penalize_prefixes
        )
        losers = sorted(real_losers + sym_members)
        dst_map: dict[str, str] = {}
        skipped: list[dict] = []
        for loser in losers:
            loser_abs = os.path.abspath(loser)
            try:
                rel = os.path.relpath(loser_abs, base)
            except ValueError:
                rel = os.path.basename(loser_abs)
            planned_dst = os.path.join(cold_abs, rel)
            src_root = _matching_root(loser_abs, roots_abs, base)
            if not apply:
                check = plan_safe_cold_move(
                    loser_abs,
                    src_root=src_root,
                    cold_root=cold_abs,
                    dst=planned_dst,
                    extra_symlink_roots=roots_abs,
                )
                if check["action"] == "skip":
                    skipped.append({"src": check["src"], "reason": check["reason"]})
                else:
                    dst_map[loser] = check["dst"]
            else:
                dst_map[loser] = planned_dst
        plan.append({
            "canonical": canonical,
            "losers": losers,
            "dst_map": dst_map,
            "skipped": skipped,
        })

    if not apply:
        return plan

    for entry in plan:
        canonical = entry["canonical"]
        for loser in entry["losers"]:
            if loser not in entry["dst_map"]:
                continue
            planned_dst = entry["dst_map"][loser]
            loser_abs = os.path.abspath(loser)
            src_root = _matching_root(loser_abs, roots_abs, base)
            res = execute_safe_cold_move(
                loser_abs,
                src_root=src_root,
                cold_root=cold_abs,
                dst=planned_dst,
                manifest_path=manifest_path,
                reason=f"near-dup-merge; keeper={canonical}",
                stage="neardup",
                path_style=path_style,
                extra_symlink_roots=roots_abs,
            )
            if res["action"] == "skip":
                entry["dst_map"].pop(loser, None)
                entry["skipped"].append({"src": res["src"], "reason": res["reason"]})
            else:
                entry["dst_map"][loser] = res["dst"]
    return plan
