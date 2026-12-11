"""Append-only Cold Tier Feedback Records (``REQ-RET-06``, ``REQ-IF-05A``).

Post-use outcome ratings (``useful`` or ``not_useful``) and missing-context gap
notes are stored strictly as immutable, append-only ``Cold Tier`` JSON entries
(``context-engine/feedback@1``, ``advisory=True``, ``is_truth_source=False``).
Recording feedback NEVER modifies ``Hot Tier`` files or alters live recall
rankings; operators inspect accumulated signals via ``audit feedback``.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from ..utils import hashing, manifests
from ..utils.paths import to_local
from ..utils.sqlite_io import atomic_write_bytes
from ._cold_move import has_any_symlink_ancestor, is_within_root

FEEDBACK_SCHEMA = "context-engine/feedback@1"
STAGE = "feedback"
VALID_RATINGS: tuple[str, ...] = ("useful", "not_useful")

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_TS_RE = re.compile(r"[^0-9TZ]")


class FeedbackError(ValueError):
    """Raised when a Feedback Record fails validation or containment checks."""


@dataclass(frozen=True)
class FeedbackReceipt:
    """Receipt returned after appending one Cold Tier Feedback Record."""

    feedback_id: str
    target: str
    rating: str
    cold_path: str
    sha256: str
    advisory: bool
    is_truth_source: bool
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": FEEDBACK_SCHEMA,
            "feedback_id": self.feedback_id,
            "target": self.target,
            "rating": self.rating,
            "cold_path": self.cold_path,
            "sha256": self.sha256,
            "advisory": self.advisory,
            "is_truth_source": self.is_truth_source,
            "recorded_at": self.recorded_at,
        }


def _validate_feedback_root(cold_root: str, hot_root: Optional[str]) -> str:
    if not cold_root or not str(cold_root).strip():
        raise FeedbackError("cold_root / ingest_root is required for feedback recording")
    cold_local = os.path.abspath(to_local(cold_root))
    if has_any_symlink_ancestor(cold_local):
        raise FeedbackError(
            f"cold_root contains a symbolic link component: {cold_root!r}"
        )
    if hot_root:
        hot_local = os.path.abspath(to_local(hot_root))
        if is_within_root(cold_local, hot_local, resolve=True):
            raise FeedbackError(
                f"cold_root ({cold_root!r}) must not resolve inside hot_root ({hot_root!r})"
            )
    return cold_local


def record_feedback(
    *,
    target: str,
    rating: str,
    cold_root: str,
    manifest_path: str,
    note: str = "",
    target_sha256: Optional[str] = None,
    task: str = "",
    role: str = "",
    recorded_by: str = "",
    hot_root: Optional[str] = None,
    path_style: str = "native",
) -> FeedbackReceipt:
    """Append one immutable ``context-engine/feedback@1`` record under ``cold_root``."""
    target_s = str(target or "").strip()
    if not target_s:
        raise FeedbackError("feedback 'target' must be a non-empty identifier or path")

    rating_s = str(rating or "").strip().lower()
    if rating_s not in VALID_RATINGS:
        raise FeedbackError(
            f"feedback 'rating' must be one of {', '.join(VALID_RATINGS)}; got {rating!r}"
        )

    sha_norm: Optional[str] = None
    if target_sha256 is not None and str(target_sha256).strip():
        cand = str(target_sha256).strip()
        if not _SHA256_RE.match(cand):
            raise FeedbackError(
                f"feedback 'target_sha256' must be a 64-character hex digest, got {target_sha256!r}"
            )
        sha_norm = cand.upper()

    if not manifest_path or not str(manifest_path).strip():
        raise FeedbackError("manifest_path is required for feedback recording")

    cold_dir = _validate_feedback_root(cold_root, hot_root)
    fb_dir = os.path.join(cold_dir, "feedback")

    recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    uid = uuid.uuid4().hex[:10]
    feedback_id = f"FB-{_SAFE_TS_RE.sub('', recorded_at)}-{uid}"
    doc: dict[str, Any] = {
        "schema": FEEDBACK_SCHEMA,
        "advisory": True,
        "is_truth_source": False,
        "feedback_id": feedback_id,
        "target": target_s,
        "rating": rating_s,
        "note": str(note or "").strip(),
        "recorded_at": recorded_at,
    }
    if sha_norm:
        doc["target_sha256"] = sha_norm
    if str(task or "").strip():
        doc["task"] = str(task).strip()
    if str(role or "").strip():
        doc["role"] = str(role).strip()
    if str(recorded_by or "").strip():
        doc["recorded_by"] = str(recorded_by).strip()

    body = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    content_sha = hashing.sha256_bytes(body)

    filename = f"feedback.{_SAFE_TS_RE.sub('', recorded_at)}.{uid}.json"
    cold_path = os.path.join(fb_dir, filename)
    os.makedirs(fb_dir, exist_ok=True)
    if not is_within_root(cold_path, cold_dir, resolve=True):
        raise FeedbackError(f"resolved feedback path escapes cold_root: {cold_path!r}")

    atomic_write_bytes(cold_path, body)
    try:
        manifests.append(
            manifest_path,
            op="record_feedback",
            src_abs=None,
            dst_abs=cold_path,
            sha256=content_sha,
            size_bytes=len(body),
            reason=f"advisory feedback: rating={rating_s}; target={target_s}",
            stage=STAGE,
            reversible=True,
            path_style=path_style,
        )
    except BaseException:
        try:
            os.unlink(cold_path)
        except OSError:
            pass
        raise
    return FeedbackReceipt(
        feedback_id=feedback_id,
        target=target_s,
        rating=rating_s,
        cold_path=cold_path,
        sha256=content_sha,
        advisory=True,
        is_truth_source=False,
        recorded_at=recorded_at,
    )


def audit_feedback(feedback_root: str) -> dict[str, Any]:
    """Read-only summary of all ``context-engine/feedback@1`` records beneath ``feedback_root``."""
    root_local = os.path.abspath(to_local(feedback_root)) if feedback_root else ""
    if not root_local or not os.path.isdir(root_local):
        return {
            "root": feedback_root or "",
            "total": 0,
            "useful": 0,
            "not_useful": 0,
            "by_target": [],
            "gaps": [],
        }

    total = 0
    useful = 0
    not_useful = 0
    per_target: dict[str, dict[str, Any]] = {}
    gaps: list[dict[str, Any]] = []

    for dirpath, dirnames, filenames in os.walk(root_local):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.lower().endswith(".json"):
                continue
            fpath = os.path.join(dirpath, name)
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    payload = json.load(fh)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(payload, dict) or payload.get("schema") != FEEDBACK_SCHEMA:
                continue
            rating = str(payload.get("rating") or "").strip().lower()
            if rating not in VALID_RATINGS:
                continue
            target = str(payload.get("target") or "").strip() or "(unknown)"
            note = str(payload.get("note") or "").strip()
            recorded_at = str(payload.get("recorded_at") or "").strip()

            total += 1
            if rating == "useful":
                useful += 1
            else:
                not_useful += 1

            bucket = per_target.setdefault(
                target,
                {"target": target, "useful": 0, "not_useful": 0, "total": 0, "notes": []},
            )
            bucket[rating] += 1
            bucket["total"] += 1
            if note:
                bucket["notes"].append(note)
                gaps.append(
                    {
                        "target": target,
                        "rating": rating,
                        "note": note,
                        "recorded_at": recorded_at,
                    }
                )

    by_target = sorted(
        per_target.values(),
        key=lambda row: (-int(row["not_useful"]), -int(row["total"]), str(row["target"])),
    )
    gaps.sort(key=lambda g: (g["recorded_at"], g["target"], g["note"]))
    return {
        "root": feedback_root,
        "total": total,
        "useful": useful,
        "not_useful": not_useful,
        "by_target": by_target,
        "gaps": gaps,
    }
