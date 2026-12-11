"""Shared containment, symlink, and non-overwriting cold-move helpers.

Used across Layer-0 lineage moves, near-duplicate cold moves, and cadence
hot-surface dedup so every Cold Tier move enforces identical invariants:

* Symlinks and files traversed through symlinked ancestors are skipped with
  ``reason="symlink"`` (symlink and target left intact, zero manifest rows).
* Non-symlink sources outside ``src_root`` or resolved destinations escaping
  ``cold_root`` are skipped with ``reason="escape"`` (source intact, zero bytes
  written outside ``cold_root``, zero manifest rows).
* Pre-existing cold destinations are never overwritten: distinct colliding
  revisions move to lowercase 8-hex ``<stem>-<sha8><ext>``; if that suffixed
  path is also occupied (regardless of byte equality), the move is skipped with
  ``reason="collision"`` (pre-existing files untouched, source intact, zero
  manifest rows).
"""
from __future__ import annotations

import os
import shutil

from ..utils import manifests
from ..utils.hashing import sha256_file


def has_symlink_component(
    path: str,
    *,
    stop_root: str | None = None,
    check_stop: bool = False,
) -> bool:
    """Return True if ``path`` is a symlink or has a symlinked ancestor under ``stop_root``."""
    p = os.path.abspath(path)
    if os.path.islink(p):
        return True
    if stop_root is None:
        return False

    stop = os.path.abspath(stop_root)
    try:
        common = os.path.commonpath([p, stop])
    except ValueError:
        return False
    if common != stop:
        return False

    cur = os.path.dirname(p)
    while cur != stop:
        if os.path.islink(cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return bool(check_stop and os.path.islink(stop))


def has_any_symlink_ancestor(
    path: str,
    *,
    org_root: str | None = None,
    extra_roots: list[str] | None = None,
) -> bool:
    """Check whether ``path`` is a symlink or sits beneath a symlinked root/ancestor."""
    if os.path.islink(os.path.abspath(path)):
        return True
    if org_root is not None and has_symlink_component(
        path, stop_root=org_root, check_stop=False
    ):
        return True
    for root in extra_roots or []:
        if has_symlink_component(path, stop_root=root, check_stop=True):
            return True
    return False


def is_within_root(path: str, root: str, *, resolve: bool = True) -> bool:
    """Return True iff ``path`` lies within ``root`` (using realpath when ``resolve=True``)."""
    p = os.path.realpath(path) if resolve else os.path.abspath(path)
    r = os.path.realpath(root) if resolve else os.path.abspath(root)
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False


def _destination_within_cold_root(dst: str, cold_root_abs: str) -> bool:
    """Verify both resolved destination and its parent directory lie inside ``cold_root``."""
    cold_real = os.path.realpath(cold_root_abs)
    dst_real = os.path.realpath(dst)
    parent_real = os.path.realpath(os.path.dirname(dst))
    try:
        dst_ok = os.path.commonpath([cold_real, dst_real]) == cold_real
        parent_ok = os.path.commonpath([cold_real, parent_real]) == cold_real
    except ValueError:
        return False
    return dst_ok and parent_ok and dst_real != cold_real


def plan_safe_cold_move(
    src: str,
    *,
    src_root: str,
    cold_root: str,
    dst: str | None = None,
    sha256: str | None = None,
    extra_symlink_roots: list[str] | None = None,
) -> dict:
    """Validate and compute the safe destination for a Cold Tier move without mutating."""
    src_abs = os.path.abspath(src)
    src_root_abs = os.path.abspath(src_root)
    cold_root_abs = os.path.abspath(cold_root)

    # 1. Symlink / symlinked-ancestor guard (REQ-SEC-02D)
    if has_any_symlink_ancestor(
        src_abs, org_root=src_root_abs, extra_roots=extra_symlink_roots
    ):
        return {"action": "skip", "src": src_abs, "reason": "symlink"}

    # 2. Non-symlink source containment check (REQ-SEC-02A)
    if not (
        is_within_root(src_abs, src_root_abs, resolve=False)
        and is_within_root(src_abs, src_root_abs, resolve=True)
    ):
        return {"action": "skip", "src": src_abs, "reason": "escape"}

    # Compute target destination
    if dst is not None:
        base_dst = os.path.abspath(dst)
    else:
        rel = os.path.relpath(src_abs, src_root_abs)
        base_dst = os.path.abspath(os.path.join(cold_root_abs, rel))

    # 3. Resolved destination containment check (REQ-SEC-02A)
    if not _destination_within_cold_root(base_dst, cold_root_abs):
        return {"action": "skip", "src": src_abs, "reason": "escape"}

    digest = sha256.upper() if sha256 else sha256_file(src_abs)

    # 4. Non-overwriting collision policy (REQ-SEC-02)
    if not os.path.lexists(base_dst):
        final_dst = base_dst
    else:
        stem, ext = os.path.splitext(base_dst)
        suffixed_dst = f"{stem}-{digest[:8].lower()}{ext}"
        if not _destination_within_cold_root(suffixed_dst, cold_root_abs):
            return {"action": "skip", "src": src_abs, "reason": "escape"}
        if os.path.lexists(suffixed_dst):
            return {"action": "skip", "src": src_abs, "reason": "collision"}
        final_dst = suffixed_dst

    return {
        "action": "move",
        "src": src_abs,
        "dst": final_dst,
        "sha256": digest,
    }


def execute_safe_cold_move(
    src: str,
    *,
    src_root: str,
    cold_root: str,
    manifest_path: str,
    reason: str,
    stage: str,
    dst: str | None = None,
    sha256: str | None = None,
    path_style: str = "native",
    extra_symlink_roots: list[str] | None = None,
) -> dict:
    """Validate, execute, and manifest-log a single safe Cold Tier move."""
    plan = plan_safe_cold_move(
        src,
        src_root=src_root,
        cold_root=cold_root,
        dst=dst,
        sha256=sha256,
        extra_symlink_roots=extra_symlink_roots,
    )
    if plan["action"] != "move":
        return plan

    src_abs = plan["src"]
    final_dst = plan["dst"]
    digest = plan["sha256"]
    cold_root_abs = os.path.abspath(cold_root)

    os.makedirs(os.path.dirname(final_dst), exist_ok=True)
    if not _destination_within_cold_root(final_dst, cold_root_abs):
        return {"action": "skip", "src": src_abs, "reason": "escape"}
    if os.path.lexists(final_dst):
        return {"action": "skip", "src": src_abs, "reason": "collision"}

    size_bytes = os.path.getsize(src_abs)
    shutil.move(src_abs, final_dst)
    manifests.append(
        manifest_path,
        op="move",
        src_abs=src_abs,
        dst_abs=final_dst,
        sha256=digest,
        size_bytes=size_bytes,
        reason=reason,
        stage=stage,
        reversible=True,
        path_style=path_style,
    )
    return {
        "action": "move",
        "src": src_abs,
        "dst": final_dst,
        "sha256": digest,
        "size_bytes": size_bytes,
    }
