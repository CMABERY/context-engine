"""Supersede-not-erase helper for Artifacts and Findings (``REQ-PRV-07``).

Moves a superseded Markdown Artifact or ``finding@1`` JSON record to the Cold
Tier via the shared non-overwriting cold-move guard, records an explicit
``supersedes`` edge on the newer revision pointing to the superseded SHA-256,
and logs the move in the Provenance Ledger so the superseded record stays
resolvable by its 64-character uppercase ``sha256``.
"""
from __future__ import annotations

import json
import os
from typing import Any

import yaml

from ..utils import hashing, manifests
from ..utils.frontmatter import parse_frontmatter
from ..utils.paths import to_local
from ..utils.sqlite_io import atomic_write_bytes
from ._cold_move import execute_safe_cold_move, has_any_symlink_ancestor, plan_safe_cold_move


class SupersedeError(ValueError):
    """Raised when a supersede operation cannot be safely completed."""


def _prepare_markdown_supersedes(new_path: str, old_sha: str) -> tuple[bytes, str, str, bool]:
    """Build updated Markdown bytes with ``supersedes -> old_sha`` without mutating disk."""
    with open(new_path, "rb") as fh:
        orig_bytes = fh.read()
    prev_sha = hashing.sha256_bytes(orig_bytes)
    raw = orig_bytes.decode("utf-8")
    fm = parse_frontmatter(raw)
    if fm.has_frontmatter and not fm.valid:
        raise SupersedeError(f"cannot attach supersedes edge to malformed YAML: {new_path!r}")

    data: dict[str, Any] = dict(fm.data) if fm.has_frontmatter else {}
    already_sup = str(data.get("supersedes") or "").strip().upper() == old_sha
    raw_links = data.get("links")
    links_list: list[Any] = list(raw_links) if isinstance(raw_links, list) else []
    already_link = any(
        isinstance(item, dict)
        and str(item.get("type", "")).strip().lower() == "supersedes"
        and str(item.get("target", "")).strip().upper() == old_sha
        for item in links_list
    )
    if already_sup and already_link:
        return orig_bytes, prev_sha, prev_sha, False

    data["supersedes"] = old_sha
    if not already_link:
        links_list.append({"type": "supersedes", "target": old_sha})
    data["links"] = links_list

    body = fm.body if fm.has_frontmatter else raw
    dumped = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).strip()
    out_bytes = f"---\n{dumped}\n---\n{body.lstrip(chr(10))}".encode("utf-8")
    return out_bytes, hashing.sha256_bytes(out_bytes), prev_sha, True


def _prepare_json_supersedes(new_path: str, old_sha: str) -> tuple[bytes, str, str, bool]:
    """Build updated JSON bytes with ``supersedes: old_sha`` without mutating disk."""
    with open(new_path, "rb") as fh:
        orig_bytes = fh.read()
    prev_sha = hashing.sha256_bytes(orig_bytes)
    try:
        payload = json.loads(orig_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise SupersedeError(f"invalid JSON at {new_path!r}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SupersedeError(f"JSON record at {new_path!r} must be an object")

    if str(payload.get("supersedes") or "").strip().upper() == old_sha:
        return orig_bytes, prev_sha, prev_sha, False

    payload["supersedes"] = old_sha
    out_bytes = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    return out_bytes, hashing.sha256_bytes(out_bytes), prev_sha, True

def supersede_record(
    old_path: str,
    new_path: str,
    *,
    src_root: str,
    cold_root: str,
    manifest_path: str,
    apply: bool = True,
    path_style: str = "native",
) -> dict[str, Any]:
    """Supersede ``old_path`` with ``new_path``, moving ``old_path`` to ``cold_root``.

    * Computes ``old_sha`` over ``old_path`` before moving.
    * Validates safe cold-move containment/collision before any mutation.
    * Attaches an explicit ``supersedes`` edge referencing ``old_sha`` on
      ``new_path`` (frontmatter ``supersedes`` + ``links`` for Markdown;
      ``supersedes`` field for JSON Findings).
    * Moves ``old_path`` into ``cold_root`` and logs the move in the Provenance
      Ledger so ``provenance.resolve(index_db, old_sha)`` resolves to the Cold
      Tier copy with ``current=True``.
    """
    old_local = os.path.abspath(to_local(old_path))
    new_local = os.path.abspath(to_local(new_path))

    if not os.path.isfile(old_local):
        raise SupersedeError(f"superseded source does not exist: {old_path!r}")
    if not os.path.isfile(new_local):
        raise SupersedeError(f"replacement record does not exist: {new_path!r}")
    if has_any_symlink_ancestor(new_local, org_root=os.path.abspath(to_local(src_root))):
        raise SupersedeError(
            f"refusing to modify symlinked replacement record: {new_path!r}"
        )
    if os.path.realpath(old_local) == os.path.realpath(new_local):
        raise SupersedeError("old_path and new_path must be distinct files")

    plan = plan_safe_cold_move(
        old_local, src_root=src_root, cold_root=cold_root, sha256=None
    )
    if plan["action"] != "move":
        raise SupersedeError(
            f"cannot safely move superseded record to cold tier "
            f"(reason={plan.get('reason')!r}): {old_path!r}"
        )

    old_sha = str(plan["sha256"]).upper()
    dst_path = str(plan["dst"])

    # Prepare & validate replacement bytes in memory BEFORE any filesystem mutation.
    if new_local.lower().endswith(".json"):
        new_bytes, new_sha, prev_new_sha, changed = _prepare_json_supersedes(new_local, old_sha)
    else:
        new_bytes, new_sha, prev_new_sha, changed = _prepare_markdown_supersedes(
            new_local, old_sha
        )

    if not apply:
        return {
            "status": "planned",
            "old_path": old_local,
            "old_sha256": old_sha,
            "cold_path": dst_path,
            "new_path": new_local,
            "supersedes": old_sha,
        }

    # Move old record to Cold Tier FIRST so a failed cold move leaves new_path untouched.
    move_res = execute_safe_cold_move(
        old_local,
        src_root=src_root,
        cold_root=cold_root,
        manifest_path=manifest_path,
        stage="supersede",
        reason=f"superseded by {new_sha}",
        path_style=path_style,
    )
    if move_res["action"] != "move":
        raise SupersedeError(
            f"cold move failed during supersede (reason={move_res.get('reason')!r})"
        )

    if changed:
        atomic_write_bytes(new_local, new_bytes)

    manifests.append(
        manifest_path,
        op="supersede_link",
        src_abs=None,
        dst_abs=new_local,
        sha256=new_sha,
        size_bytes=len(new_bytes),
        reason=f"supersedes {old_sha}",
        stage="supersede",
        reversible=False,
        path_style=path_style,
        old_sha256=prev_new_sha if changed else None,
        new_sha256=new_sha if changed else None,
    )

    return {
        "status": "superseded",
        "old_path": old_local,
        "old_sha256": old_sha,
        "cold_path": str(move_res["dst"]),
        "new_path": new_local,
        "new_sha256": new_sha,
        "supersedes": old_sha,
    }
