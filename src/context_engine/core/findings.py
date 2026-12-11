"""Spelunk-style research Findings (`context-engine/finding@1`), external Citations,
shape lint, and citation staleness evaluation.

Implements:
* ``REQ-PRV-01``: Reject any Finding with an empty or invalid Citation list with
  zero filesystem or ledger writes.
* ``REQ-PRV-02``: External Citations require non-empty ``title``, schemed ``uri``
  (``https``, ``http``, ``urn``, ``git``, or ``file``), non-empty ``channel``,
  and ISO-8601 UTC ``originated_at`` + ``fetched_at`` timestamps.
* ``REQ-PRV-03``: Accept local 64-hex ``sha256`` digests case-insensitively on
  input and store canonical UPPERCASE digests across Finding JSON and the
  Provenance Ledger.
* ``REQ-PRV-04``: Store accepted Findings under ``context-engine/finding@1`` as
  immutable, idempotent, advisory Cold Tier records (``advisory=True``,
  ``is_truth_source=False``) linked to an ``investigation_id`` (with required
  explicit ``admissibility`` per owner-approved Slice 4 default).
* ``REQ-PRV-05`` / ``TBR-5``: Lint Finding lede (``<= 240`` chars) and detail
  (``<= 1,200`` chars), emitting explicit lint rule codes (warn on length;
  missing citations always rejected).
* ``REQ-PRV-06`` / ``TBR-4``: Flag recalled Artifacts/Findings carrying external
  Citations as ``stale=True`` whenever ``fetched_at`` age exceeds
  ``citation_max_age_days`` (default ``7`` days).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from ..models import validate_admissibility
from ..utils import hashing, manifests
from ..utils.paths import to_local
from ..utils.sqlite_io import atomic_write_bytes
from ._cold_move import has_any_symlink_ancestor, is_within_root

FINDING_SCHEMA = "context-engine/finding@1"
STAGE = "ingest_finding"

ALLOWED_CITATION_SCHEMES: tuple[str, ...] = ("https", "http", "urn", "git", "file")
EXTERNAL_ONLY_SCHEMES: tuple[str, ...] = ("https", "http", "urn", "git")

DEFAULT_CITATION_MAX_AGE_DAYS = 7
DEFAULT_FINDING_LEDE_MAX_CHARS = 240
DEFAULT_FINDING_DETAIL_MAX_CHARS = 1200

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ISO_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]00:00|[+-]0000)$"
)


class FindingError(ValueError):
    """Raised when a Finding or Citation fails schema/containment validation."""


@dataclass(frozen=True)
class Finding:
    """An advisory research finding bound to an Investigation and Citations."""

    investigation_id: str
    lede: str
    citations: tuple[dict[str, Any], ...]
    admissibility: str
    detail: str = ""
    title: str = ""
    finding_id: str = ""
    supersedes: Optional[str] = None
    tags: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Finding":
        if not isinstance(data, dict):
            raise FindingError(f"finding payload must be a mapping, got {type(data).__name__}")
        raw_adm = data.get("admissibility")
        if raw_adm is None or not isinstance(raw_adm, str) or not raw_adm.strip():
            raise FindingError(
                "finding requires an explicit 'admissibility' level "
                "(public | internal | private | proprietary)"
            )
        try:
            admissibility = validate_admissibility(raw_adm)
        except ValueError as exc:
            raise FindingError(str(exc)) from exc

        inv_raw = data.get("investigation_id")
        if not isinstance(inv_raw, str) or not inv_raw.strip():
            raise FindingError("finding is missing required non-empty string 'investigation_id'")
        inv_id = inv_raw.strip()

        lede_raw = data.get("lede")
        if not isinstance(lede_raw, str) or not lede_raw.strip():
            raise FindingError("finding is missing required non-empty string 'lede'")
        lede = lede_raw.strip()

        detail_raw = data.get("detail")
        if detail_raw is not None and not isinstance(detail_raw, str):
            raise FindingError("finding 'detail' must be a string")
        detail = (detail_raw or "").strip()

        title_raw = data.get("title")
        if title_raw is not None and not isinstance(title_raw, str):
            raise FindingError("finding 'title' must be a string")
        title = (title_raw or "").strip()

        fid_raw = data.get("finding_id")
        if fid_raw is not None and not isinstance(fid_raw, str):
            raise FindingError("finding 'finding_id' must be a string")
        finding_id = (fid_raw or "").strip()

        raw_citations = data.get("citations")
        validated = validate_citations(raw_citations)

        raw_sup = data.get("supersedes")
        supersedes: Optional[str] = None
        if raw_sup is not None:
            if not isinstance(raw_sup, str):
                raise FindingError("finding 'supersedes' must be a string")
            sup_s = raw_sup.strip()
            if sup_s:
                supersedes = sup_s.upper() if _SHA256_RE.match(sup_s) else sup_s

        raw_tags = data.get("tags")
        if raw_tags is None:
            raw_tags = []
        if not isinstance(raw_tags, (list, tuple)) or any(
            not isinstance(t, str) for t in raw_tags
        ):
            raise FindingError("finding 'tags' must be a list of strings")
        tags = tuple(t.strip() for t in raw_tags if t.strip())
        return cls(
            investigation_id=inv_id,
            lede=lede,
            detail=detail,
            title=title,
            finding_id=finding_id,
            admissibility=admissibility,
            citations=tuple(validated),
            supersedes=supersedes,
            tags=tags,
        )


@dataclass(frozen=True)
class FindingReceipt:
    """Result of ingesting one Finding into the Cold Tier."""

    finding_id: str
    investigation_id: str
    cold_path: str
    sha256: str
    admissibility: str
    advisory: bool
    is_truth_source: bool
    duplicate: bool
    warnings: tuple[dict[str, str], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": FINDING_SCHEMA,
            "finding_id": self.finding_id,
            "investigation_id": self.investigation_id,
            "cold_path": self.cold_path,
            "sha256": self.sha256,
            "admissibility": self.admissibility,
            "advisory": self.advisory,
            "is_truth_source": self.is_truth_source,
            "duplicate": self.duplicate,
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# Timestamp & Citation validation (REQ-PRV-01, REQ-PRV-02, REQ-PRV-03)
# ---------------------------------------------------------------------------

def _format_utc_datetime(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_timestamp(value: Any, *, field_name: str = "timestamp") -> datetime:
    """Parse a strict ISO-8601 UTC timestamp string (or aware UTC datetime)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise FindingError(
                f"citation {field_name!r} datetime must use UTC timezone offset, got {value!r}"
            )
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise FindingError(f"citation {field_name!r} must be a non-empty ISO-8601 UTC string")
    raw = value.strip()
    if not _ISO_UTC_RE.match(raw):
        raise FindingError(
            f"citation {field_name!r} must be an ISO-8601 UTC timestamp "
            f"(e.g. '2026-12-10T00:00:00Z'), got {value!r}"
        )
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    if re.search(r"[+-]0000$", normalized):
        normalized = normalized[:-5] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise FindingError(
            f"citation {field_name!r} is not a valid ISO-8601 UTC timestamp: {value!r}"
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise FindingError(
            f"citation {field_name!r} must use UTC timezone offset, got {value!r}"
        )
    return dt.astimezone(timezone.utc)


def _validate_uri(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise FindingError("external citation 'uri' must be a non-empty string")
    uri = raw.strip()
    if any(ch.isspace() for ch in uri):
        raise FindingError(f"citation 'uri' must not contain whitespace: {uri!r}")
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if not scheme or scheme not in ALLOWED_CITATION_SCHEMES:
        raise FindingError(
            f"citation 'uri' must use an explicit scheme in "
            f"{', '.join(ALLOWED_CITATION_SCHEMES)}; got {uri!r}"
        )
    if scheme in ("http", "https"):
        if not parts.netloc:
            raise FindingError(f"citation 'uri' with scheme {scheme!r} requires a host: {uri!r}")
    elif not (parts.netloc or parts.path):
        raise FindingError(f"citation 'uri' requires a non-empty target after scheme: {uri!r}")
    return uri


def validate_citation(raw: Any) -> dict[str, Any]:
    """Validate one local or external Citation and return a normalized dict."""
    if not isinstance(raw, dict):
        raise FindingError(f"each citation must be a mapping, got {type(raw).__name__}")

    out = dict(raw)
    has_sha = "sha256" in raw and raw["sha256"] is not None
    has_uri = "uri" in raw and raw["uri"] is not None

    if has_sha:
        sha_raw = raw["sha256"]
        if not isinstance(sha_raw, str) or not _SHA256_RE.match(sha_raw.strip()):
            raise FindingError(
                f"local citation 'sha256' must be a 64-character hex digest, got {sha_raw!r}"
            )
        out["sha256"] = sha_raw.strip().upper()
        if has_uri:
            out["uri"] = _validate_uri(raw["uri"])
        # If external provenance keys are supplied alongside sha256, validate them too.
        ext_keys = ("channel", "originated_at", "fetched_at")
        uri_scheme = urlsplit(str(out.get("uri") or "")).scheme.lower()
        if any(k in raw and raw[k] is not None for k in ext_keys) or (
            uri_scheme in EXTERNAL_ONLY_SCHEMES
        ):
            _validate_external_fields(raw, out)
        return out

    # External citation: all five fields are mandatory (REQ-PRV-02).
    _validate_external_fields(raw, out)
    return out


def _validate_external_fields(raw: dict[str, Any], out: dict[str, Any]) -> None:
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise FindingError("external citation requires a non-empty 'title'")
    out["title"] = title.strip()

    out["uri"] = _validate_uri(raw.get("uri"))

    channel = raw.get("channel")
    if not isinstance(channel, str) or not channel.strip():
        raise FindingError("external citation requires a non-empty 'channel'")
    out["channel"] = channel.strip()

    orig_raw = raw.get("originated_at")
    orig_dt = parse_utc_timestamp(orig_raw, field_name="originated_at")
    out["originated_at"] = (
        _format_utc_datetime(orig_dt) if isinstance(orig_raw, datetime) else str(orig_raw).strip()
    )

    fetched_raw = raw.get("fetched_at")
    fetched_dt = parse_utc_timestamp(fetched_raw, field_name="fetched_at")
    out["fetched_at"] = (
        _format_utc_datetime(fetched_dt)
        if isinstance(fetched_raw, datetime)
        else str(fetched_raw).strip()
    )

def validate_citations(raw_list: Any) -> list[dict[str, Any]]:
    """Validate a non-empty list of Citations (REQ-PRV-01)."""
    if not isinstance(raw_list, (list, tuple)) or len(raw_list) == 0:
        raise FindingError("finding must include a non-empty 'citations' list")
    return [validate_citation(item) for item in raw_list]


# ---------------------------------------------------------------------------
# Shape lint (REQ-PRV-05 / TBR-5) & Staleness (REQ-PRV-06 / TBR-4)
# ---------------------------------------------------------------------------

def lint_finding(
    finding: Finding | dict[str, Any],
    *,
    lede_max_chars: int = DEFAULT_FINDING_LEDE_MAX_CHARS,
    detail_max_chars: int = DEFAULT_FINDING_DETAIL_MAX_CHARS,
) -> list[dict[str, str]]:
    """Return explicit lint flags for Finding length ceilings and missing citations."""
    if isinstance(finding, Finding):
        lede = finding.lede
        detail = finding.detail
        citations: Any = finding.citations
    elif isinstance(finding, dict):
        lede = str(finding.get("lede") or "").strip()
        detail = str(finding.get("detail") or "").strip()
        citations = finding.get("citations")
    else:
        raise FindingError(f"unsupported finding type: {type(finding).__name__}")

    flags: list[dict[str, str]] = []
    if not isinstance(citations, (list, tuple)) or len(citations) == 0:
        flags.append(
            {
                "rule": "finding:missing_citations",
                "severity": "error",
                "detail": "finding has no citations (rejected under REQ-PRV-01)",
            }
        )
    if len(lede) > lede_max_chars:
        flags.append(
            {
                "rule": "finding:lede_over_chars",
                "severity": "warning",
                "detail": f"lede {len(lede)} chars > max {lede_max_chars}",
            }
        )
    if len(detail) > detail_max_chars:
        flags.append(
            {
                "rule": "finding:detail_over_chars",
                "severity": "warning",
                "detail": f"detail {len(detail)} chars > max {detail_max_chars}",
            }
        )
    return flags


def evaluate_citation_staleness(
    citations: Any,
    *,
    max_age_days: int = DEFAULT_CITATION_MAX_AGE_DAYS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Evaluate external citation staleness against ``max_age_days`` (REQ-PRV-06).

    Returns ``{"stale": bool, "fetched_at": Optional[str], "stale_citations": [...],
    "citations": [...]}``. Citations lacking ``fetched_at`` (e.g. pure local
    sha256 citations) are never marked stale.
    """
    if now is None:
        now_utc = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=timezone.utc)
    else:
        now_utc = now.astimezone(timezone.utc)

    if not isinstance(citations, (list, tuple)):
        return {
            "stale": False,
            "fetched_at": None,
            "stale_citations": [],
            "citations": [],
        }

    enriched: list[dict[str, Any]] = []
    stale_list: list[dict[str, Any]] = []
    oldest_any: Optional[tuple[datetime, str]] = None
    oldest_stale: Optional[tuple[datetime, str]] = None
    unparseable_stale: Optional[str] = None

    for item in citations:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        orig_raw = entry.get("originated_at")
        if isinstance(orig_raw, datetime):
            entry["originated_at"] = _format_utc_datetime(orig_raw)
        fetched_raw = entry.get("fetched_at")
        if isinstance(fetched_raw, datetime) or (
            isinstance(fetched_raw, str) and fetched_raw.strip()
        ):
            try:
                fetched_dt = parse_utc_timestamp(fetched_raw, field_name="fetched_at")
            except FindingError:
                raw_s = fetched_raw.strip() if isinstance(fetched_raw, str) else str(fetched_raw)
                entry["fetched_at"] = raw_s
                entry["stale"] = True
                stale_list.append(entry)
                if unparseable_stale is None:
                    unparseable_stale = raw_s
                enriched.append(entry)
                continue
            fetched_str = (
                _format_utc_datetime(fetched_dt)
                if isinstance(fetched_raw, datetime)
                else fetched_raw.strip()
            )
            entry["fetched_at"] = fetched_str
            age_days = (now_utc - fetched_dt).total_seconds() / 86400.0
            is_stale = age_days > float(max_age_days)
            entry["stale"] = is_stale
            if oldest_any is None or fetched_dt < oldest_any[0]:
                oldest_any = (fetched_dt, fetched_str)
            if is_stale:
                stale_list.append(entry)
                if oldest_stale is None or fetched_dt < oldest_stale[0]:
                    oldest_stale = (fetched_dt, fetched_str)
        else:
            entry["stale"] = False
        enriched.append(entry)

    chosen_fetched = (
        oldest_stale[1]
        if oldest_stale is not None
        else (
            unparseable_stale
            if unparseable_stale is not None
            else (oldest_any[1] if oldest_any is not None else None)
        )
    )
    return {
        "stale": bool(stale_list),
        "fetched_at": chosen_fetched,
        "stale_citations": stale_list,
        "citations": enriched,
    }


# ---------------------------------------------------------------------------
# Immutable Cold Tier Finding persistence (REQ-PRV-04, REQ-IF-05A)
# ---------------------------------------------------------------------------

def _safe(value: str, limit: int = 64) -> str:
    return _UNSAFE_RE.sub("_", str(value)).strip("._-")[:limit]


def _validate_cold_root(cold_root: str, hot_root: Optional[str]) -> str:
    if not cold_root or not str(cold_root).strip():
        raise FindingError("cold_root / ingest_root is required for finding ingestion")
    cold_local = os.path.abspath(to_local(cold_root))
    if has_any_symlink_ancestor(cold_local):
        raise FindingError(
            f"cold_root contains a symbolic link component: {cold_root!r}"
        )
    if hot_root:
        hot_local = os.path.abspath(to_local(hot_root))
        if is_within_root(cold_local, hot_local, resolve=True):
            raise FindingError(
                f"cold_root ({cold_root!r}) must not resolve inside hot_root ({hot_root!r})"
            )
    return cold_local


def _finding_document(rec: Finding) -> tuple[dict[str, Any], str]:
    """Build deterministic ``context-engine/finding@1`` payload + finding_id."""
    local_sources: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    for c in rec.citations:
        sha = c.get("sha256")
        if isinstance(sha, str) and _SHA256_RE.match(sha):
            up = sha.upper()
            if up not in seen_shas:
                seen_shas.add(up)
                src_entry: dict[str, Any] = {"sha256": up}
                if c.get("title"):
                    src_entry["title"] = str(c["title"])
                if c.get("uri"):
                    src_entry["uri"] = str(c["uri"])
                local_sources.append(src_entry)

    core_doc: dict[str, Any] = {
        "schema": FINDING_SCHEMA,
        "advisory": True,
        "is_truth_source": False,
        "investigation_id": rec.investigation_id,
        "admissibility": rec.admissibility,
        "title": rec.title or rec.lede[:80],
        "lede": rec.lede,
        "detail": rec.detail,
        "citations": [dict(c) for c in rec.citations],
        "sources": local_sources,
    }
    if rec.supersedes:
        core_doc["supersedes"] = rec.supersedes
    if rec.tags:
        core_doc["tags"] = list(rec.tags)

    finding_id = rec.finding_id
    if not finding_id:
        core_bytes = (
            json.dumps(core_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        finding_id = f"FND-{hashing.sha256_bytes(core_bytes)[:12]}"

    doc = dict(core_doc)
    doc["finding_id"] = finding_id
    return doc, finding_id


def ingest_finding(
    finding: Finding | dict[str, Any],
    *,
    cold_root: str,
    manifest_path: str,
    hot_root: Optional[str] = None,
    lede_max_chars: int = DEFAULT_FINDING_LEDE_MAX_CHARS,
    detail_max_chars: int = DEFAULT_FINDING_DETAIL_MAX_CHARS,
    path_style: str = "native",
) -> FindingReceipt:
    """Validate and store a Finding as an immutable advisory Cold Tier JSON file.

    Performs zero filesystem or ledger writes on validation or containment error
    (``REQ-PRV-01``..``05``, ``REQ-IF-05A``).
    """
    rec = finding if isinstance(finding, Finding) else Finding.from_dict(finding)
    # Re-validate even if caller constructed Finding dataclass directly
    rec = Finding.from_dict(
        {
            "investigation_id": rec.investigation_id,
            "lede": rec.lede,
            "detail": rec.detail,
            "title": rec.title,
            "finding_id": rec.finding_id,
            "admissibility": rec.admissibility,
            "citations": list(rec.citations),
            "supersedes": rec.supersedes,
            "tags": list(rec.tags),
        }
    )
    if not manifest_path or not str(manifest_path).strip():
        raise FindingError("manifest_path is required for finding ingestion")

    cold_dir = _validate_cold_root(cold_root, hot_root)
    warnings_list = lint_finding(
        rec,
        lede_max_chars=lede_max_chars,
        detail_max_chars=detail_max_chars,
    )

    doc, finding_id = _finding_document(rec)
    body = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    content_sha = hashing.sha256_bytes(body)

    inv_slug = _safe(rec.investigation_id) or "inv"
    filename = f"finding.{inv_slug}.{content_sha[:16]}.json"
    cold_path = os.path.join(cold_dir, filename)
    if not is_within_root(cold_path, cold_dir, resolve=False):
        raise FindingError(f"derived finding path escapes cold_root: {cold_path!r}")

    if os.path.islink(cold_path):
        raise FindingError(f"refusing to write finding to symlink path: {cold_path!r}")
    duplicate = (
        os.path.isfile(cold_path) and hashing.sha256_file(cold_path) == content_sha
    )
    if not duplicate:
        os.makedirs(cold_dir, exist_ok=True)
        # Re-check containment after ensuring directory exists
        if not is_within_root(cold_path, cold_dir, resolve=True):
            raise FindingError(f"resolved finding path escapes cold_root: {cold_path!r}")
        atomic_write_bytes(cold_path, body)
        try:
            cited_shas = [str(s["sha256"]) for s in doc.get("sources", []) if s.get("sha256")]
            reason_bits = [
                f"advisory finding: id={finding_id}",
                f"investigation={rec.investigation_id}",
                f"admissibility={rec.admissibility}",
            ]
            if cited_shas:
                reason_bits.append(f"cited_sha256={','.join(cited_shas)}")
            manifests.append(
                manifest_path,
                op="ingest_finding",
                src_abs=None,
                dst_abs=cold_path,
                sha256=content_sha,
                size_bytes=len(body),
                reason="; ".join(reason_bits),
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
    return FindingReceipt(
        finding_id=finding_id,
        investigation_id=rec.investigation_id,
        cold_path=cold_path,
        sha256=content_sha,
        admissibility=rec.admissibility,
        advisory=True,
        is_truth_source=False,
        duplicate=duplicate,
        warnings=tuple(warnings_list),
    )
