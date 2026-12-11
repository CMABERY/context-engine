"""Context-pack compiler.

``render_pack`` is a **pure** function: given role + task + already-retrieved hot
(and optional cold) hits, it emits the markdown pack deterministically. It does
no I/O, so it is unit-tested by injecting recall results — no backend required.

``compile_pack`` validates ``max_admissibility`` and role policy before recall,
skips cold retrieval for hot-only roles, hydrates live recall hits directly from
contained on-disk file bytes (computing full 64-character uppercase SHA-256
digests, parsing LF/CRLF frontmatter or JSON admissibility, and inheriting the
strictest label from citing Hot Tier artifacts onto Cold Tier hits), excludes
unmapped/out-of-root/missing/malformed/unrecognized-label hits unconditionally,
and reports excluded hits solely as combined per-tier aggregate counts.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from typing import Any, Optional

from ..core.findings import FINDING_SCHEMA, evaluate_citation_staleness
from ..models import (
    ADMISSIBILITY_LEVELS,
    EngineConfig,
    PackRequest,
    admissibility_rank,
    validate_admissibility,
)
from ..utils.frontmatter import extract_raw_sha256s, parse_frontmatter
from ..utils.paths import to_local
from .templates import RoleSpec, get_role

_SHA256_RE = re.compile(r"^[0-9A-Fa-f]{64}$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


def _fmt_hits(hits: list[dict]) -> list[str]:
    lines = []
    for h in hits:
        path = h.get("path", "?")
        score = h.get("score")
        sha = h.get("sha256")
        score_s = f" — score {score:.3f}" if isinstance(score, (int, float)) else ""
        sha_s = f" — sha256 `{str(sha)}`" if sha else ""
        extras: list[str] = []
        fid = h.get("finding_id")
        if isinstance(fid, str) and fid.strip():
            extras.append(f"id `{fid.strip()}`")
        fetched_at = h.get("fetched_at")
        if h.get("stale"):
            extras.append(f"STALE (fetched_at `{fetched_at or 'unknown'}`)")
        elif isinstance(fetched_at, str) and fetched_at.strip():
            extras.append(f"fetched_at `{fetched_at.strip()}`")
        raw_cits = h.get("citations")
        if isinstance(raw_cits, list):
            uris: list[str] = []
            for c in raw_cits:
                if isinstance(c, dict):
                    u = c.get("uri")
                    if isinstance(u, str) and u.strip() and u.strip() not in uris:
                        uris.append(u.strip())
            if uris:
                extras.append("citations: " + ", ".join(uris))
        extra_s = (" — " + " — ".join(extras)) if extras else ""
        lines.append(f"- `{path}`{score_s}{sha_s}{extra_s}")
    return lines

def _section(title: str, body_lines: list[str]) -> str:
    body = "\n".join(body_lines) if body_lines else "_(none)_"
    return f"## {title}\n\n{body}\n"


def _parse_optional_label(raw: Any) -> tuple[bool, Optional[str]]:
    """Parse a hit or file admissibility label strictly.

    Returns ``(ok, label)`` where:
    * ``(True, None)`` means key absent or explicitly ``None`` (caller may default to
      ``internal``).
    * ``(True, level)`` means recognized level in ``ADMISSIBILITY_LEVELS``.
    * ``(False, None)`` means unrecognized label (e.g. ``""``, unknown string, non-str),
      which triggers unconditional exclusion under REQ-PCK-02B.
    """
    if raw is None:
        return True, None
    if not isinstance(raw, str):
        return False, None
    level = raw.strip().lower()
    if level in ADMISSIBILITY_LEVELS:
        return True, level
    return False, None


def resolve_locator(
    locator: str,
    collection_roots: dict[str, str],
) -> Optional[str]:
    """Resolve a recall locator to a real file contained under ``collection_roots``.

    Returns ``None`` for empty/absolute locators, unmapped collections, ``..``
    traversals, symlinks escaping the mapped root, or non-existent files.
    """
    if not isinstance(locator, str) or not locator.strip() or "\x00" in locator:
        return None
    clean = locator.strip()
    for sep in ("?", "#"):
        if sep in clean:
            clean = clean[: clean.index(sep)]
    for scheme in ("qmd://", "local://"):
        if clean.startswith(scheme):
            clean = clean[len(scheme):]
            break
    clean = clean.replace("\\", "/")
    if not clean or clean.startswith("/") or _DRIVE_PREFIX_RE.match(clean):
        return None
    if "/" not in clean:
        return None
    collection, rel = clean.split("/", 1)
    if not collection or not rel:
        return None

    root = collection_roots.get(collection)
    if not root or "\x00" in root:
        return None
    try:
        root_real = os.path.realpath(to_local(root))
        if not os.path.isdir(root_real):
            return None

        candidate = os.path.join(root_real, *rel.split("/"))
        cand_real = os.path.realpath(candidate)
        common = os.path.commonpath([root_real, cand_real])
        if common != root_real or cand_real == root_real:
            return None
        if not os.path.isfile(cand_real):
            return None
    except (ValueError, OSError):
        return None
    return cand_real


def _read_and_parse_file(
    file_path: str,
) -> tuple[bool, Optional[str], Optional[str], dict[str, Any]]:
    """Read file bytes once and return ``(ok, sha256_upper, own_label, extra_meta)``.

    Returns ``(False, None, None, {})`` on unreadable files, malformed frontmatter
    or malformed JSON, unrecognized ``admissibility`` labels, or ``finding@1``
    JSON files omitting their required explicit ``admissibility`` label.
    """
    try:
        with open(file_path, "rb") as fh:
            raw_bytes = fh.read()
    except OSError:
        return False, None, None, {}

    sha256 = hashlib.sha256(raw_bytes).hexdigest().upper()
    text = raw_bytes.decode("utf-8", errors="replace")

    if file_path.lower().endswith(".json"):
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return False, None, None, {}
        if not isinstance(payload, dict):
            return False, None, None, {}
        ok_lbl, label = _parse_optional_label(payload.get("admissibility"))
        if not ok_lbl:
            return False, None, None, {}
        # Owner-approved Slice 4 policy: finding@1 requires explicit admissibility.
        if payload.get("schema") == FINDING_SCHEMA and label is None:
            return False, None, None, {}
        extra: dict[str, Any] = {}
        if payload.get("schema") == FINDING_SCHEMA:
            extra["schema"] = FINDING_SCHEMA
            if payload.get("finding_id"):
                extra["finding_id"] = str(payload["finding_id"])
            if payload.get("investigation_id"):
                extra["investigation_id"] = str(payload["investigation_id"])
            if isinstance(payload.get("citations"), list):
                extra["citations"] = list(payload["citations"])
        return True, sha256, label, extra

    fm = parse_frontmatter(text)
    if not fm.valid:
        return False, None, None, {}
    ok_lbl, label = _parse_optional_label(fm.data.get("admissibility"))
    if not ok_lbl:
        return False, None, None, {}
    extra_md: dict[str, Any] = {}
    if fm.data.get("id"):
        extra_md["artifact_id"] = str(fm.data["id"])
    if isinstance(fm.data.get("citations"), list):
        extra_md["citations"] = list(fm.data["citations"])
    return True, sha256, label, extra_md

def _scan_hot_citations(
    hot_root: Optional[str],
) -> tuple[bool, dict[str, str], set[str]]:
    """Walk ``hot_root`` (excluding ``_inbox``) to build cold-inheritance metadata.

    Returns ``(hot_root_available, digest_to_max_label, tainted_digests)``:
    * Unconfigured or missing ``hot_root`` -> ``(False, {}, set())``.
    * Malformed YAML frontmatter -> raw frontmatter scanned case-insensitively
      for 64-hex digests, adding matches to ``tainted_digests`` (REQ-PCK-02C).
    * Parsed hot artifact with unrecognized ``admissibility`` -> its cited
      64-hex digests are added to ``tainted_digests`` (REQ-PCK-02C).
    * Parsed hot artifact with absent/None ``admissibility`` contributes
      ``"internal"`` to its cited digests (REQ-PCK-02A).
    """
    if not hot_root:
        return False, {}, set()
    root_local = to_local(hot_root)
    if not os.path.isdir(root_local):
        return False, {}, set()

    max_labels: dict[str, str] = {}
    tainted: set[str] = set()
    walk_failed = False

    def _on_walk_error(_exc: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True

    for dirpath, dirnames, filenames in os.walk(root_local, onerror=_on_walk_error):
        if walk_failed:
            return False, {}, set()
        dirnames[:] = sorted(d for d in dirnames if d != "_inbox")
        for name in sorted(filenames):
            if not name.lower().endswith(".md"):
                continue
            fpath = os.path.join(dirpath, name)
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                return False, {}, set()

            fm = parse_frontmatter(text)
            if not fm.valid:
                tainted.update(extract_raw_sha256s(fm.raw_frontmatter))
                continue

            sources = fm.data.get("sources")
            if not isinstance(sources, list) or not sources:
                continue
            cited: set[str] = set()
            for entry in sources:
                if not isinstance(entry, dict):
                    continue
                raw_sha = entry.get("sha256")
                if isinstance(raw_sha, str) and _SHA256_RE.fullmatch(raw_sha.strip()):
                    cited.add(raw_sha.strip().upper())
            if not cited:
                continue

            ok_lbl, parsed_lbl = _parse_optional_label(fm.data.get("admissibility"))
            if not ok_lbl:
                tainted.update(cited)
                continue

            effective = parsed_lbl if parsed_lbl is not None else "internal"
            eff_rank = admissibility_rank(effective)
            for digest in cited:
                prev = max_labels.get(digest)
                if prev is None or eff_rank > admissibility_rank(prev):
                    max_labels[digest] = effective

    if walk_failed:
        return False, {}, set()

    return True, max_labels, tainted


def _hydrate_and_filter_live(
    hits: list[dict],
    *,
    tier: str,
    max_admissibility: str,
    collection_roots: dict[str, str],
    hot_citations: Optional[tuple[bool, dict[str, str], set[str]]] = None,
) -> tuple[list[dict], int]:
    """Hydrate live hits from disk bytes and enforce admissibility + fail-closed rules."""
    allowed_rank = admissibility_rank(max_admissibility)
    included: list[dict] = []
    excluded_count = 0

    hot_root_ok, digest_max_labels, tainted_digests = (
        hot_citations if hot_citations is not None else (False, {}, set())
    )

    for hit in hits:
        locator = str(hit.get("path", ""))
        resolved = resolve_locator(locator, collection_roots)
        if resolved is None:
            excluded_count += 1
            continue

        ok_file, sha256, own_label, extra_meta = _read_and_parse_file(resolved)
        if not ok_file or sha256 is None:
            excluded_count += 1
            continue

        effective = own_label if own_label is not None else "internal"

        if tier == "cold":
            if not hot_root_ok or sha256 in tainted_digests:
                excluded_count += 1
                continue
            inherited = digest_max_labels.get(sha256)
            if inherited is not None and (
                admissibility_rank(inherited) > admissibility_rank(effective)
            ):
                effective = inherited

        if admissibility_rank(effective) > allowed_rank:
            excluded_count += 1
            continue

        hydrated = dict(hit)
        hydrated["sha256"] = sha256
        hydrated["admissibility"] = effective
        for key, val in extra_meta.items():
            hydrated[key] = val
        included.append(hydrated)

    return included, excluded_count


def _filter_injected_hits(
    hits: list[dict], max_admissibility: str,
) -> tuple[list[dict], int]:
    """Filter pre-hydrated injected hits with fail-closed unrecognized-label handling."""
    allowed_rank = admissibility_rank(max_admissibility)
    included: list[dict] = []
    excluded_count = 0

    for hit in hits:
        ok_lbl, parsed_lbl = _parse_optional_label(hit.get("admissibility"))
        if not ok_lbl:
            excluded_count += 1
            continue
        effective = parsed_lbl if parsed_lbl is not None else "internal"
        if admissibility_rank(effective) <= allowed_rank:
            included.append(hit)
        else:
            excluded_count += 1

    return included, excluded_count



def _attach_citations_and_staleness(
    hits: list[dict[str, Any]],
    *,
    max_age_days: int,
    now: Optional[datetime],
) -> list[dict[str, Any]]:
    """Attach external Citation metadata and staleness status (REQ-PCK-01A / REQ-PRV-06)."""
    out: list[dict[str, Any]] = []
    for hit in hits:
        item = dict(hit)
        raw_cits = item.get("citations")
        if isinstance(raw_cits, list) and raw_cits:
            st = evaluate_citation_staleness(
                raw_cits, max_age_days=max_age_days, now=now
            )
            item["citations"] = st["citations"]
            item["stale"] = bool(st["stale"])
            if st["fetched_at"] is not None:
                item["fetched_at"] = st["fetched_at"]
        elif isinstance(item.get("fetched_at"), str) and item["fetched_at"].strip():
            st = evaluate_citation_staleness(
                [{"fetched_at": item["fetched_at"]}],
                max_age_days=max_age_days,
                now=now,
            )
            item["stale"] = bool(st["stale"])
            if st["fetched_at"] is not None:
                item["fetched_at"] = st["fetched_at"]
        out.append(item)
    return out


def _stale_risk_lines(hits: list[dict[str, Any]], *, max_age_days: int) -> list[str]:
    """Build explicit Risks lines for every included stale item (REQ-PCK-05)."""
    lines: list[str] = []
    for hit in hits:
        if not hit.get("stale"):
            continue
        ident = (
            hit.get("finding_id")
            or hit.get("artifact_id")
            or hit.get("id")
            or hit.get("path")
            or "unknown"
        )
        fetched_at = hit.get("fetched_at") or "unknown"
        lines.append(
            f"Stale external citation on {ident} (fetched_at={fetched_at}; "
            f"exceeds {max_age_days}d TTL) — re-verify before acting."
        )
    return lines

def _redacted_exclusion_note(tier: str, count: int) -> list[str]:
    if count <= 0:
        return []
    return [f"{count} {tier} hit(s) excluded by admissibility or hydration policy."]


def _hit_domain(
    hit: dict[str, Any],
    *,
    hot_collection: Optional[str],
    hot_root: Optional[str],
) -> Optional[str]:
    """Infer a Hot Tier hit's domain (first path segment under hot collection / hot_root)."""
    explicit = hit.get("domain")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    path = str(hit.get("path", "")).replace("\\", "/")
    scheme = path.find("://")
    if scheme != -1:
        path = path[scheme + 3:]
    for sep in ("?", "#"):
        idx = path.find(sep)
        if idx != -1:
            path = path[:idx]
    if hot_root:
        hr = hot_root.replace("\\", "/").rstrip("/")
        if hr and (path == hr or path.startswith(hr + "/")):
            path = path[len(hr):]
    segments = [seg for seg in path.split("/") if seg]
    if segments and hot_collection and segments[0] == hot_collection:
        segments = segments[1:]
    elif segments and segments[0] == "hot":
        segments = segments[1:]
    if len(segments) >= 2:
        return segments[0].lower()
    return None


def _apply_prefer_domains_boost(
    hits: list[dict[str, Any]],
    prefer_domains: list[str],
    *,
    boost: float,
    hot_collection: Optional[str],
    hot_root: Optional[str],
) -> list[dict[str, Any]]:
    """Multiply scores of preferred-domain hot hits by ``boost`` (>= 1.0) and re-rank.

    Retains all cross-domain hits in the candidate set (``REQ-RET-05``).
    Empty ``prefer_domains`` is a strict no-op.
    """
    if boost < 1.0:
        raise ValueError(f"prefer_domain_boost must be >= 1.0, got {boost!r}")
    prefer = {str(d).strip().lower() for d in prefer_domains if str(d).strip()}
    if not prefer or not hits:
        return hits

    indexed: list[tuple[int, float, dict[str, Any]]] = []
    for orig_idx, hit in enumerate(hits):
        item = dict(hit)
        dom = _hit_domain(item, hot_collection=hot_collection, hot_root=hot_root)
        raw_score = item.get("score")
        base_score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
        if dom is not None and dom in prefer:
            boosted = round(base_score * boost, 6)
            if isinstance(raw_score, (int, float)):
                item["score"] = boosted
            sort_score = boosted
        else:
            sort_score = base_score
        indexed.append((orig_idx, sort_score, item))

    indexed.sort(key=lambda entry: (-entry[1], entry[0]))
    return [entry[2] for entry in indexed]

def render_pack(*, project: str, role: str, task: str, objective: str,
                hot: list[dict], cold: list[dict],
                exclusions: list[str], assumptions: list[str], risks: list[str],
                role_spec: Optional[RoleSpec] = None,
                weak_hot: bool = False) -> str:
    """Render a context pack to markdown. Pure — no I/O."""
    spec = role_spec or get_role(role)

    parts: list[str] = []
    parts.append(f"# Context Pack — {project} / {role}\n")
    parts.append(
        "> Role-specific projection of governed memory. sha256 is the source "
        "authority; paths are hints. Do not read the raw corpus unless this pack "
        "directs you to.\n"
    )

    parts.append(_section("Objective", [objective or "_(derive from the task below)_"]))
    parts.append(_section("Role", [spec.framing]))
    parts.append(_section("Task", [task]))

    parts.append(_section(
        f"Included hot artifacts ({len(hot)})",
        _fmt_hits(hot) or ["_No hot artifacts surfaced for this task._"]))

    if spec.include_cold:
        cold_lines = [f"_Cold access: {spec.cold_reason}_", ""]
        cold_lines.extend(_fmt_hits(cold) or ["_No cold evidence surfaced._"])
        parts.append(_section(f"Cold evidence ({len(cold)})", cold_lines))
    else:
        parts.append(_section("Cold evidence", [
            f"_Omitted — {spec.cold_reason}_"]))

    parts.append(_section("Exclusions", [f"- {e}" for e in exclusions]))
    parts.append(_section("Assumptions", [f"- {a}" for a in assumptions]))

    risk_lines = [f"- {r}" for r in risks]
    if weak_hot:
        risk_lines.append(
            "- Hot recall was weak (top hot score below the rerank floor); the "
            "included hot artifacts may be loosely related to the task.")
    parts.append(_section("Risks", risk_lines))

    parts.append(_section("Verification requirements",
                          [f"- {v}" for v in spec.verification_requirements]))

    parts.append(_section("Next action",
                          [spec.next_action.format(task=task, project=project)]))

    return "\n".join(parts).rstrip() + "\n"


def compile_pack_data(
    request: PackRequest,
    *,
    config: Optional[EngineConfig] = None,
    recall_runner=None,
    recall_results: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compile a context pack and return a redacted structured payload + Markdown.

    Enforces ``REQ-PCK-03`` and ``REQ-IF-03B``: excluded hits are reported solely
    as aggregate per-tier counts (``excluded_counts`` and redacted exclusion
    notes), omitting every excluded path, title, snippet, identifier, digest,
    and label from all structured fields and rendered Markdown.
    """
    config = config or EngineConfig()
    max_admissibility = validate_admissibility(request.max_admissibility)
    spec = get_role(request.role)

    is_live = recall_results is None
    adapter_roots: dict[str, str] = dict(config.qmd.collection_roots)
    if is_live:
        from ..adapters.base import get_recall_adapter
        adapter = get_recall_adapter(config, runner=recall_runner)
        adapter_roots = adapter.collection_roots()
        recall_results = adapter.recall(
            request.task,
            include_cold=spec.include_cold,
        )

    assert recall_results is not None
    raw_hot = list(recall_results.get("hot", []))
    raw_cold = list(recall_results.get("cold", [])) if spec.include_cold else []

    if is_live:
        hot_hits, hot_excluded = _hydrate_and_filter_live(
            raw_hot,
            tier="hot",
            max_admissibility=max_admissibility,
            collection_roots=adapter_roots,
        )
        if spec.include_cold and raw_cold:
            hot_citations = _scan_hot_citations(config.hot_root)
            cold_hits, cold_excluded = _hydrate_and_filter_live(
                raw_cold,
                tier="cold",
                max_admissibility=max_admissibility,
                collection_roots=adapter_roots,
                hot_citations=hot_citations,
            )
        else:
            cold_hits, cold_excluded = [], 0
    else:
        hot_hits, hot_excluded = _filter_injected_hits(raw_hot, max_admissibility)
        if spec.include_cold:
            cold_hits, cold_excluded = _filter_injected_hits(raw_cold, max_admissibility)
        else:
            cold_hits, cold_excluded = [], 0

    if request.prefer_domains:
        hot_hits = _apply_prefer_domains_boost(
            hot_hits,
            request.prefer_domains,
            boost=config.prefer_domain_boost,
            hot_collection=config.qmd.hot_collection,
            hot_root=config.hot_root,
        )

    hot = _attach_citations_and_staleness(
        hot_hits[: request.max_hot],
        max_age_days=config.citation_max_age_days,
        now=now,
    )
    cold = (
        _attach_citations_and_staleness(
            cold_hits[: request.max_cold],
            max_age_days=config.citation_max_age_days,
            now=now,
        )
        if spec.include_cold
        else []
    )
    weak_hot = bool(recall_results.get("weak_hot", False))
    cold_excluded_reported = cold_excluded if spec.include_cold else 0

    exclusions = (
        list(spec.default_exclusions)
        + list(request.exclusions)
        + _redacted_exclusion_note("hot", hot_excluded)
        + (_redacted_exclusion_note("cold", cold_excluded_reported) if spec.include_cold else [])
    )
    risks = list(request.risks)
    if recall_results.get("error"):
        risks.append(
            "Recall backend reported an error during retrieval; results may be incomplete."
        )
    risks.extend(
        _stale_risk_lines(hot + cold, max_age_days=config.citation_max_age_days)
    )
    objective = request.objective or (
        f"Equip the {request.role} agent to act on the task using governed memory.")
    markdown = render_pack(
        project=request.project, role=request.role, task=request.task,
        objective=objective, hot=hot, cold=cold, exclusions=exclusions,
        assumptions=list(request.assumptions), risks=risks,
        role_spec=spec, weak_hot=weak_hot)

    return {
        "project": request.project,
        "role": request.role,
        "task": request.task,
        "objective": objective,
        "max_admissibility": max_admissibility,
        "include_cold": spec.include_cold,
        "cold_reason": spec.cold_reason,
        "hot": hot,
        "cold": cold,
        "excluded_counts": {
            "hot": hot_excluded,
            "cold": cold_excluded_reported,
        },
        "exclusions": exclusions,
        "assumptions": list(request.assumptions),
        "risks": risks,
        "weak_hot": weak_hot,
        "verification_requirements": list(spec.verification_requirements),
        "next_action": spec.next_action.format(task=request.task, project=request.project),
        "markdown": markdown,
    }


def compile_pack(
    request: PackRequest,
    *,
    config: Optional[EngineConfig] = None,
    recall_runner=None,
    recall_results: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> str:
    """Compile a context pack for ``request``.

    Validates ``request.max_admissibility`` and ``request.role`` prior to any
    recall call. When ``recall_results`` is omitted, runs recall via the
    configured recall adapter (skipping cold recall when ``spec.include_cold``
    is False), hydrates every live hit directly from on-disk bytes, and
    attaches external Citation staleness before rendering.
    """
    return str(compile_pack_data(
        request,
        config=config,
        recall_runner=recall_runner,
        recall_results=recall_results,
        now=now,
    )["markdown"])
