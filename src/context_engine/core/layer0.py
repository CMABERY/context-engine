"""Layer-0 lossless cleanup driver. Dry-run by default; ``apply`` mutates + logs.

Policy (preserve-all, dedup-redundant):

* DELETE byte-identical redundant non-symlink ``*.md`` copies in the live tree
  and within the held root (one canonical per hash survives; recoverable by
  sha256 in the manifest). Byte-identical ``(N)`` accidental copies are handled
  here too — the keeper is the base name, so the ``(N)`` copy is redundant.
* MOVE true revision lineages (non-symlink ``(N).md`` files that DIFFER from
  their base) cold to the superseded root, preserving structure and never
  overwriting existing cold files (supersede-not-erase).
* Hard guards:
  - Strictly ``*.md`` (case-insensitive) outside ``exclude_globs``.
  - Symlinks and files under symlinked ancestors are skipped (``reason="symlink"``).
  - Non-symlink sources outside ``org_root`` or resolved destinations outside
    ``superseded_root`` are skipped (``reason="escape"``).
  - Colliding destinations disambiguate to lowercase ``<stem>-<sha8><ext>``;
    occupied suffixed destinations are skipped (``reason="collision"``).
"""
from __future__ import annotations

import os

from ..models import DEFAULT_EXCLUDE_GLOBS
from ..utils import manifests
from ..utils.hashing import scan
from ._cold_move import (
    execute_safe_cold_move,
    has_any_symlink_ancestor,
    plan_safe_cold_move,
)
from .dedup import _under, classify_version_pairs, held_dupes, live_tree_dupes

STAGE = "layer0"


def _add_skip(skipped: list[dict], seen: set[tuple[str, str]],
              src: str, reason: str) -> None:
    key = (os.path.abspath(src), reason)
    if key not in seen:
        seen.add(key)
        skipped.append({"src": key[0], "reason": reason})


def run(*, org_root: str, live_roots: list[str], held_root: str,
        superseded_root: str, manifest_path: str, apply: bool = False,
        exclude_globs: list[str] | None = None,
        path_style: str = "native") -> dict:
    """Plan (or execute) the Layer-0 lossless cleanup. Returns counts + ``skipped``."""
    excludes = list(exclude_globs) if exclude_globs is not None else (
        list(DEFAULT_EXCLUDE_GLOBS) + ["Archives/**", "archives/**", "zips/**"])

    skipped: list[dict] = []
    skipped_seen: set[tuple[str, str]] = set()
    all_roots = list(live_roots) + [held_root]

    raw_index = scan(org_root, excludes, extensions=(".md",))
    # .md-scoped + exclude symlinks from duplicate sets (recording candidate symlinks).
    clean_index: dict[str, list[str]] = {}
    for sha, paths in raw_index.items():
        md_paths = [p for p in paths if p.lower().endswith(".md")]
        if not md_paths:
            continue
        real_paths: list[str] = []
        sym_paths: list[str] = []
        for p in md_paths:
            if has_any_symlink_ancestor(p, org_root=org_root, extra_roots=all_roots):
                sym_paths.append(p)
            else:
                real_paths.append(p)
        # Only report symlinked files that actually participated in a duplicate candidate.
        if len(md_paths) >= 2:
            for sp in sym_paths:
                if _under(sp, live_roots) or _under(sp, [held_root]):
                    _add_skip(skipped, skipped_seen, sp, "symlink")
        if real_paths:
            clean_index[sha] = real_paths

    live = live_tree_dupes(clean_index, live_roots, held_root)
    held = held_dupes(clean_index, held_root)
    pairs = classify_version_pairs(
        live_roots, exclude_globs=excludes, org_root=org_root, md_only=True,
    )

    for pair in pairs:
        if pair["kind"] == "symlink":
            _add_skip(skipped, skipped_seen, pair["variant"], "symlink")

    lineage_candidates = [pair for pair in pairs if pair["kind"] == "lineage"]
    # A lineage variant also byte-identical to a canonical elsewhere is handled
    # by the delete pass; drop it from the move list so the split is exact.
    live_redundant = {r for d in live for r in d["redundant"]}
    lineage_candidates = [
        pair for pair in lineage_candidates if pair["variant"] not in live_redundant
    ]

    # Pre-plan lineage moves for accurate dry-run counts & skipped reporting.
    planned_lineage: list[dict] = []
    for pair in lineage_candidates:
        move_plan = plan_safe_cold_move(
            pair["variant"],
            src_root=org_root,
            cold_root=superseded_root,
            sha256=pair["variant_sha"],
            extra_symlink_roots=live_roots,
        )
        if move_plan["action"] == "skip":
            _add_skip(skipped, skipped_seen, move_plan["src"], move_plan["reason"])
        else:
            planned_lineage.append(pair)

    if not apply:
        return {
            "live_delete": sum(len(d["redundant"]) for d in live),
            "held_delete": sum(len(d["redundant"]) for d in held),
            "lineage_move": len(planned_lineage),
            "skipped": skipped,
        }

    live_deleted = 0
    held_deleted = 0
    lineage_moved = 0

    # DELETE live-tree redundant copies (canonical preserved; symlinks never deleted).
    for d in live:
        for red in d["redundant"]:
            if has_any_symlink_ancestor(red, org_root=org_root, extra_roots=live_roots):
                _add_skip(skipped, skipped_seen, red, "symlink")
                continue
            if not os.path.exists(red):
                continue
            size = os.path.getsize(red)
            manifests.append(
                manifest_path, op="delete", src_abs=red, dst_abs=None,
                sha256=d["sha256"], size_bytes=size, stage=STAGE, reversible=True,
                reason=f"dedup:live-tree byte-identical; canonical={d['canonical']}",
                path_style=path_style)
            os.remove(red)
            live_deleted += 1

    # MOVE lineage variants cold safely (non-overwriting, containment-checked).
    for pair in planned_lineage:
        if not os.path.lexists(pair["variant"]):
            continue
        res = execute_safe_cold_move(
            pair["variant"],
            src_root=org_root,
            cold_root=superseded_root,
            manifest_path=manifest_path,
            reason=f"lineage:older revision superseded; base={pair['base']}",
            stage=STAGE,
            sha256=pair["variant_sha"],
            path_style=path_style,
            extra_symlink_roots=live_roots,
        )
        if res["action"] == "skip":
            _add_skip(skipped, skipped_seen, res["src"], res["reason"])
        else:
            lineage_moved += 1

    # DELETE held redundant copies (one-per-hash kept; symlinks never deleted).
    for d in held:
        for red in d["redundant"]:
            if has_any_symlink_ancestor(red, org_root=org_root, extra_roots=[held_root]):
                _add_skip(skipped, skipped_seen, red, "symlink")
                continue
            if not os.path.exists(red):
                continue
            size = os.path.getsize(red)
            manifests.append(
                manifest_path, op="delete", src_abs=red, dst_abs=None,
                sha256=d["sha256"], size_bytes=size, stage=STAGE, reversible=True,
                reason=f"dedup:held byte-identical redundant; canonical={d['canonical']}",
                path_style=path_style)
            os.remove(red)
            held_deleted += 1

    return {
        "live_delete": live_deleted,
        "held_delete": held_deleted,
        "lineage_move": lineage_moved,
        "skipped": skipped,
    }
