"""Promotion gate: inbox -> hot/<domain>/, enforced and logged.

Four gates, in order:

1. ``chunk_lint`` passes (no section-shape flags, LF/CRLF-safe),
2. fresh gate evaluation directly from current artifact bytes, verified
   64-hex ``sources[]`` bytes, and active gating policy (any pre-existing
   ``.gate.json`` sidecar is ignored as input and overwritten only as a
   diagnostic report),
3. no-loss verification routed by the source-derived archetype — near-lossless:
   coverage >= per-archetype floor AND zero unexplained missing facts outside
   the Stripping Ledger; aggressive: zero unsupported currency/percentage/
   numeric/date claims, faithfulness >= floor, AND a non-empty Stripping Ledger,
4. frontmatter metadata checks (e.g., required ``confidence`` for configured
   types) and non-overwriting destination check.

Upon promotion, the sibling ``.gate.json`` sidecar is removed from the inbox.
"""
from __future__ import annotations

import json
import os
import shutil

from ..models import (
    DEFAULT_AGGRESSIVE_ARCHETYPES,
    DEFAULT_COVERAGE_FLOORS,
    DEFAULT_DOMAIN_MAP,
)
from ..utils import manifests
from ..utils.frontmatter import (
    find_stripping_ledger,
    normalize_newlines,
    parse_frontmatter,
)
from ..utils.secrets import scan_secrets
from . import chunk_lint, gatecalc

DEFAULT_FAITHFULNESS_FLOOR = 0.90
DEFAULT_FALLBACK_FLOOR = 0.95
DEFAULT_DOMAIN = "reference"


class PromotionError(Exception):
    """Raised when an inbox artifact fails one of the promotion gates."""

    def __init__(self, message: str, *, category: str | None = None) -> None:
        self.category = category
        super().__init__(message)


def promote(inbox_path: str, hot_root: str, manifest_path: str, *,
            index_db: str | None = None,
            domain_map: dict[str, str] | None = None,
            default_domain: str = DEFAULT_DOMAIN,
            coverage_floors: dict[str, float] | None = None,
            aggressive_archetypes: list[str] | None = None,
            faithfulness_floor: float = DEFAULT_FAITHFULNESS_FLOOR,
            require_confidence_for_types: list[str] | None = None,
            valid_confidences: list[str] | None = None,
            fallback_floor: float = DEFAULT_FALLBACK_FLOOR,
            max_est_tokens: int = chunk_lint.DEFAULT_MAX_EST_TOKENS,
            max_chars: int = chunk_lint.DEFAULT_MAX_CHARS,
            path_style: str = "native") -> dict:
    """Run all promotion gates freshly and, if they pass, move into hot/<domain>/."""
    domain_map = domain_map if domain_map is not None else DEFAULT_DOMAIN_MAP
    coverage_floors = (coverage_floors if coverage_floors is not None
                       else DEFAULT_COVERAGE_FLOORS)
    aggressive = set(aggressive_archetypes
                     if aggressive_archetypes is not None
                     else DEFAULT_AGGRESSIVE_ARCHETYPES)

    if not os.path.isfile(inbox_path):
        raise PromotionError(f"inbox artifact not found: {inbox_path}")
    with open(inbox_path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()

    # Gate 0 — block high-confidence secrets before entering Hot Tier (REQ-SEC-04A).
    secret_hits = scan_secrets(text)
    if secret_hits:
        cats = ", ".join(h["category"] for h in secret_hits)
        raise PromotionError(
            f"secret_detected: candidate matches high-confidence secret pattern(s) ({cats})",
            category="secret_detected",
        )

    # Gate 1 — chunk_lint must pass (normalize CRLF -> LF before section checks).
    flags = chunk_lint.lint_text(
        normalize_newlines(text),
        max_est_tokens=max_est_tokens,
        max_chars=max_chars,
    )
    if flags:
        raise PromotionError(f"chunk_lint failed ({len(flags)} flags): {flags[:3]}")
    # Pre-existing .gate.json sidecars are never read as authority.
    try:
        report = gatecalc.evaluate(
            inbox_path,
            index_db,
            aggressive_archetypes=list(aggressive),
            coverage_floors=coverage_floors,
            fallback_floor=fallback_floor,
        )
    except gatecalc.GateError as exc:
        raise PromotionError(str(exc), category=exc.category) from exc

    # Write freshly computed diagnostic report (informational only).
    gate_path = inbox_path + ".gate.json"
    with open(gate_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(report, ensure_ascii=False))

    fm_res = parse_frontmatter(text)
    fm = fm_res.data
    archetype = report["archetype"]

    # Gate 3 — no-loss verification, routed by source-derived archetype.
    if archetype in aggressive:
        score = float(report["faithfulness"])
        unsupported = list(report["unsupported"])
        unsupported_critical = list(report.get("unsupported_critical", []))
        if unsupported_critical:
            raise PromotionError(
                f"unsupported numeric/date/currency/percentage claim(s) "
                f"({archetype}, faithfulness={score:.3f}): "
                f"{unsupported_critical[:5]}"
            )
        if score < faithfulness_floor:
            raise PromotionError(
                f"faithfulness {score:.3f} below floor {faithfulness_floor} "
                f"({archetype}); unsupported specifics: {unsupported[:5]}"
            )
        _, ledger_body = find_stripping_ledger(fm_res.body)
        if not ledger_body.strip():
            raise PromotionError(
                f"{archetype} requires a non-empty Stripping Ledger "
                f"(documents dropped categories)"
            )
        gate_summary = f"faithfulness={score:.3f}>={faithfulness_floor}, ledger present"
    else:
        coverage = float(report["coverage"])
        unexplained = list(report["unexplained"])
        floor = coverage_floors.get(archetype, fallback_floor)
        if coverage < floor:
            raise PromotionError(
                f"coverage {coverage:.3f} below {archetype} floor {floor}"
            )
        if unexplained:
            raise PromotionError(
                f"{len(unexplained)} unexplained dropped fact(s) "
                f"(not in Stripping Ledger): {unexplained[:5]}"
            )
        gate_summary = f"coverage={coverage:.3f}>={floor}, 0 unexplained drops"

    # Gate 4 — metadata checks (sources[] already verified in Gate 2).
    required_types = {str(t).lower() for t in (require_confidence_for_types or [])}
    artifact_type = str(fm.get("type", "")).lower()
    if artifact_type in required_types:
        confidence = str(fm.get("confidence") or "").strip().lower()
        if not confidence:
            raise PromotionError(f"missing confidence for {artifact_type}")
        allowed_confidences = {str(v).lower() for v in (valid_confidences or [])}
        if allowed_confidences and confidence not in allowed_confidences:
            raise PromotionError(
                f"confidence {confidence!r} is not one of "
                f"{sorted(allowed_confidences)} for {artifact_type}"
            )

    # All gates pass — move into the domain subfolder, clean sidecar, and log.
    domain = domain_map.get(artifact_type, default_domain)
    dst_dir = os.path.join(hot_root, domain)
    os.makedirs(dst_dir, exist_ok=True)
    dst_abs = os.path.join(dst_dir, os.path.basename(inbox_path))
    if os.path.exists(dst_abs):
        raise PromotionError(
            f"destination already exists (hot name collision): {dst_abs}. "
            f"Resolve or rename the existing artifact before promoting."
        )

    sha = report["artifact_sha256"]
    size = os.path.getsize(inbox_path)
    src_abs = os.path.abspath(inbox_path)
    shutil.move(inbox_path, dst_abs)
    if os.path.exists(gate_path):
        os.remove(gate_path)

    manifests.append(
        manifest_path, op="promote",
        src_abs=src_abs, dst_abs=os.path.abspath(dst_abs),
        sha256=sha, size_bytes=size,
        reason=f"promoted {archetype} artifact ({gate_summary})",
        stage="promote", reversible=True, path_style=path_style,
    )
    return {
        "ok": True,
        "dst_abs": os.path.abspath(dst_abs),
        "archetype": archetype,
        "gate": gate_summary,
        "domain": domain,
        "report": report,
    }
