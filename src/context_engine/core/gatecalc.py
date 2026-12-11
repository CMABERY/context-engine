"""Deterministic gate evaluation and diagnostic ``.gate.json`` writer.

Verifies every cited source in ``sources[]`` against its 64-character SHA-256
digest, derives the gating archetype from verified sources, evaluates coverage
or faithfulness freshly from current artifact and verified source bytes, and
emits diagnostic Gate Reports.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

from ..models import DEFAULT_AGGRESSIVE_ARCHETYPES, DEFAULT_COVERAGE_FLOORS
from ..utils import hashing
from ..utils.frontmatter import parse_frontmatter
from ..utils.paths import to_local
from . import classify, noloss, provenance

DEFAULT_FALLBACK_FLOOR = 0.95
_SHA256_RE = re.compile(r"^[0-9A-Fa-f]{64}$")


class GateError(ValueError):
    """Raised when an artifact's citations or source digests fail verification."""

    def __init__(self, category: str, message: str) -> None:
        self.category = category
        super().__init__(f"{category}: {message}")


def verify_sources(artifact_text: str, db: str | None = None) -> list[dict]:
    """Verify every ``sources[]`` entry in ``artifact_text``.

    Raises :class:`GateError` with ``category`` in:
    * ``invalid-citation`` — malformed frontmatter, missing/empty ``sources[]``,
      or missing/non-64-hex ``sha256``.
    * ``unverifiable-source`` — valid 64-hex ``sha256`` that resolves to no
      readable local file via ``db`` or inline ``path``.
    * ``digest-mismatch`` — resolved local file(s) exist, but none match the
      cited 64-hex ``sha256``.
    """
    fm = parse_frontmatter(artifact_text)
    if not fm.has_frontmatter or not fm.valid:
        raise GateError(
            "invalid-citation",
            fm.error or "missing YAML frontmatter",
        )

    sources = fm.data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise GateError("invalid-citation", "missing or empty sources[] in frontmatter")

    db_available = bool(db and os.path.isfile(db))
    verified: list[dict] = []

    for idx, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise GateError("invalid-citation", f"sources[{idx}] must be a mapping")
        raw_sha = entry.get("sha256")
        if not isinstance(raw_sha, str) or not _SHA256_RE.fullmatch(raw_sha.strip()):
            raise GateError(
                "invalid-citation",
                f"sources[{idx}].sha256 must be a 64-character hex digest "
                f"(got {raw_sha!r})",
            )
        cited_sha = raw_sha.strip().upper()

        candidates: list[str] = []
        seen_paths: set[str] = set()

        def _add_candidate(raw_path: str) -> None:
            local = to_local(raw_path)
            if local and local not in seen_paths:
                seen_paths.add(local)
                candidates.append(local)

        if db_available and db is not None:
            try:
                rec = provenance.resolve(db, cited_sha)
            except sqlite3.Error:
                rec = {"paths": []}
            for stored in rec.get("paths", []):
                _add_candidate(str(stored))

        inline = entry.get("path")
        if inline:
            _add_candidate(str(inline))

        matched: dict | None = None
        saw_mismatch = False
        for cand in candidates:
            if not os.path.isfile(cand):
                continue
            try:
                actual_sha = hashing.sha256_file(cand)
            except OSError:
                continue
            if actual_sha == cited_sha:
                with open(cand, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                matched = {"sha256": cited_sha, "path": cand, "text": text}
                break
            saw_mismatch = True

        if matched is None:
            if saw_mismatch:
                raise GateError(
                    "digest-mismatch",
                    f"sources[{idx}] resolved file bytes do not match cited "
                    f"sha256 {cited_sha}",
                )
            raise GateError(
                "unverifiable-source",
                f"sources[{idx}] sha256 {cited_sha} resolved to no readable file",
            )
        verified.append(matched)

    return verified


def derive_archetype(
    verified_sources: list[dict],
    *,
    aggressive_archetypes: list[str] | None = None,
    coverage_floors: dict[str, float] | None = None,
    fallback_floor: float = DEFAULT_FALLBACK_FLOOR,
    governance_token: str = classify.DEFAULT_GOVERNANCE_TOKEN,
) -> str:
    """Derive the gating archetype conservatively across verified sources.

    When one or more verified sources classify as near-lossless, selects the
    near-lossless archetype with the strictest applicable ``coverage_floors``
    value. Selects aggressive faithfulness gating solely when every verified
    source classifies as aggressive.
    """
    aggressive = set(
        aggressive_archetypes
        if aggressive_archetypes is not None
        else DEFAULT_AGGRESSIVE_ARCHETYPES
    )
    floors = coverage_floors if coverage_floors is not None else DEFAULT_COVERAGE_FLOORS
    archetypes = [
        classify.classify_text(src["text"], governance_token=governance_token).name
        for src in verified_sources
    ]
    near_lossless = [a for a in archetypes if a not in aggressive]
    if near_lossless:
        return max(near_lossless, key=lambda a: floors.get(a, fallback_floor))
    return archetypes[0]


def evaluate(
    artifact_path: str,
    db: str | None = None,
    *,
    aggressive_archetypes: list[str] | None = None,
    coverage_floors: dict[str, float] | None = None,
    fallback_floor: float = DEFAULT_FALLBACK_FLOOR,
    governance_token: str = classify.DEFAULT_GOVERNANCE_TOKEN,
) -> dict:
    """Compute a fresh gate report from artifact and verified source bytes."""
    aggressive = set(
        aggressive_archetypes
        if aggressive_archetypes is not None
        else DEFAULT_AGGRESSIVE_ARCHETYPES
    )
    artifact_sha256 = hashing.sha256_file(artifact_path)
    with open(artifact_path, "r", encoding="utf-8", errors="replace") as fh:
        artifact_text = fh.read()

    verified = verify_sources(artifact_text, db)
    archetype = derive_archetype(
        verified,
        aggressive_archetypes=list(aggressive),
        coverage_floors=coverage_floors,
        fallback_floor=fallback_floor,
        governance_token=governance_token,
    )
    combined_source = "\n\n".join(src["text"] for src in verified)
    source_sha256s = [src["sha256"] for src in verified]

    if archetype in aggressive:
        r = noloss.faithfulness(combined_source, artifact_text)
        return {
            "artifact_sha256": artifact_sha256,
            "source_sha256s": source_sha256s,
            "archetype": archetype,
            "faithfulness": r["score"],
            "unsupported": r["unsupported"],
            "unsupported_critical": r["unsupported_critical"],
        }

    r = noloss.gate(combined_source, artifact_text)
    return {
        "artifact_sha256": artifact_sha256,
        "source_sha256s": source_sha256s,
        "archetype": archetype,
        "coverage": r["coverage"],
        "missing": r["missing"],
        "unexplained": r["unexplained"],
    }


def compute(
    artifact_path: str,
    archetype: str | None = None,
    db: str | None = None,
    *,
    aggressive_archetypes: list[str] | None = None,
    coverage_floors: dict[str, float] | None = None,
    fallback_floor: float = DEFAULT_FALLBACK_FLOOR,
) -> dict:
    """Compute a fresh gate report (``archetype`` hint is ignored; derived from source)."""
    del archetype
    return evaluate(
        artifact_path,
        db,
        aggressive_archetypes=aggressive_archetypes,
        coverage_floors=coverage_floors,
        fallback_floor=fallback_floor,
    )


def write_gate(
    artifact_path: str,
    archetype: str | None = None,
    db: str | None = None,
    *,
    aggressive_archetypes: list[str] | None = None,
    coverage_floors: dict[str, float] | None = None,
    fallback_floor: float = DEFAULT_FALLBACK_FLOOR,
) -> dict:
    """Compute a fresh gate report and write diagnostic ``<artifact_path>.gate.json``."""
    del archetype
    report = evaluate(
        artifact_path,
        db,
        aggressive_archetypes=aggressive_archetypes,
        coverage_floors=coverage_floors,
        fallback_floor=fallback_floor,
    )
    gate_path = artifact_path + ".gate.json"
    with open(gate_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(report, ensure_ascii=False))
    return report
