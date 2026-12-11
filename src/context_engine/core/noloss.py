"""Deterministic 'outside-signal' no-loss extractor and gate.

``extract_facts()`` pulls load-bearing signals from source text. ``gate()``
computes near-lossless coverage against the artifact body outside frontmatter
and the Stripping Ledger using whole-token matching, and reports ``unexplained``
omissions absent from the Stripping Ledger. ``faithfulness()`` runs the reverse,
hallucination-catching check for aggressive archetypes over the artifact text
outside frontmatter (exempting Markdown heading lines from proper-noun/acronym
extraction while auditing numeric, currency, percentage, and date claims across
headings, Stripping Ledger, and code fences).

Pure functions over text — no I/O, no config.
"""
from __future__ import annotations

import re

from ..utils.frontmatter import (
    find_stripping_ledger,
    normalize_newlines,
    parse_frontmatter,
)

# Full ISO-8601 timestamp (used to mask clock components after extracting the date).
_ISO_TS_RE = re.compile(
    r"(?<![A-Za-z0-9-])\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?(?![A-Za-z0-9-])"
)
# ISO date matches standalone YYYY-MM-DD, the date prefix of YYYY-MM-DDTHH:MM...,
# slash intervals (2026-07-01/2026-07-02), and hyphenated ISO date ranges
# (2026-07-01-2026-08-02).
_ISO_DATE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9-])|(?<=\d{4}-\d{2}-\d{2}-))"
    r"\d{4}-\d{2}-\d{2}"
    r"(?=(?:[Tt]\d{2}:\d{2})|(?:-\d{4}-\d{2}-\d{2}(?![A-Za-z0-9-]))|(?![A-Za-z0-9-]))"
)
_US_DATE_RE = re.compile(r"(?<![A-Za-z0-9/])\d{1,2}/\d{1,2}/\d{4}(?![A-Za-z0-9/])")

# Currency, percentage, numeric range/ratio, and standalone numeric patterns prevent
# backtracking across decimal/comma tails ($100.5a, 1,000a), preserve unary minus
# (-$100, -10%, -5), handle currency magnitude suffixes ($50M, $100k, $2B, $1.5T),
# and extract right-hand endpoints of hyphenated ranges ($500-$999, 10-20%).
_MONEY_BODY = r"\$\d+(?:,\d{3})*(?:\.\d+)?[KkMmBbTt]?(?![A-Za-z0-9%]|\.\d|,\d)"
_MONEY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9%-])-|"
    r"(?<![A-Za-z0-9$-])|"
    r"(?<=[A-Za-z0-9%]-))"
    + _MONEY_BODY
)
_PERCENT_BODY = r"\d+(?:,\d{3})*(?:\.\d+)?%(?![A-Za-z0-9%]|\.\d|,\d)"
_PERCENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9.,%-])-|"
    r"(?<![A-Za-z0-9.,$-])|"
    r"(?<=[0-9%]-))"
    + _PERCENT_BODY
)
_NUM_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9.,$/-])"
    r"\d+(?:,\d{3})*(?:\.\d+)?[-/]\d+(?:,\d{3})*(?:\.\d+)?%?"
    r"(?![A-Za-z0-9%]|\.\d|,\d|[-/]\d)"
)
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.,$-])(?<![A-Za-z0-9][_/])"
    r"(?:(?<![A-Za-z0-9-])-)?\d+(?:,\d{3})*(?:\.\d+)?"
    r"(?![A-Za-z0-9%]|\.\d|,\d|[-_/][A-Za-z0-9])"
)
_ALLCAPS_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
# Single-line multi-word proper nouns only (never crosses newlines).
_PROPER_RE = re.compile(r"\b(?:[A-Z][a-z]+)(?:[ \t]+[A-Z][a-z]+)+\b")
_DECISION_RE = re.compile(
    r"^.*\b(?:decided|decide|chose|chosen|rejected|adopt(?:ed)?|selected|"
    r"will|must|shall|deferred|settled)\b.*$",
    re.IGNORECASE | re.MULTILINE,
)
_FENCE_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)
_FENCE_LINE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_LINE_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+")
_HEADING_SEC_NUM_RE = re.compile(
    r"^([ ]{0,3}#{1,6}[ \t]+)\d+(?:\.\d+)*[.)]?[ \t]+",
    re.MULTILINE,
)
_ORDERED_LIST_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+", re.MULTILINE)
_URL_RE = re.compile(r"https?://\S+")
_PATH_RE = re.compile(r"(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_VERSION_RE = re.compile(
    r"(?<![A-Za-z0-9])v\d+(?:\.\d+)*(?:-[A-Za-z0-9.]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SEMVER_RE = re.compile(
    r"(?<![A-Za-z0-9])\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?(?![A-Za-z0-9])"
)
# Alphanumeric identifiers must contain at least one ASCII letter (so KB-1, REQ-01,
# 10-ABC stay excluded while pure-digit ranges/ratios like 42-99 or 9/10 are audited).
_ALNUM_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?=[A-Za-z0-9_/-]*[A-Za-z])"
    r"[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)+"
    r"(?![A-Za-z0-9])"
)
# Identifier tokens like REQ-01, REQ-GOV-03A, ADR-12, JIRA-45 exempted from acronym checks.
_IDENTIFIER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]+(?:-[A-Za-z]+)*-\d+[A-Za-z0-9-]*(?![A-Za-z0-9])"
)

_CURRENCY_EXACT_RE = re.compile(r"^-?\$\d+(?:,\d{3})*(?:\.\d+)?[kmbt]?$")
_PERCENT_EXACT_RE = re.compile(r"^-?\d+(?:,\d{3})*(?:\.\d+)?%$")
_NUM_RANGE_EXACT_RE = re.compile(
    r"^\d+(?:,\d{3})*(?:\.\d+)?[-/]\d+(?:,\d{3})*(?:\.\d+)?%?$"
)
_NUMBER_EXACT_RE = re.compile(r"^-?\d+(?:,\d{3})*(?:\.\d+)?$")
_DATE_EXACT_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})$")
_ISO_DATE_EXACT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATE_LEFT_RANGE_RE = re.compile(r"\d{4}-\d{2}-\d{2}-$")
_ISO_DATE_RIGHT_RANGE_RE = re.compile(r"^-\d{4}-\d{2}-\d{2}(?![a-z0-9-])")
_ISO_TIME_TAIL_RE = re.compile(r"^t\d{2}:\d{2}")


def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _is_ascii_alnum(ch: str) -> bool:
    return bool(ch) and (("a" <= ch <= "z") or ("0" <= ch <= "9"))


def whole_token_contains(fact: str, text: str) -> bool:
    """Return True iff ``fact`` appears in ``text`` as a Whole-Token Match.

    Case-insensitive and whitespace-collapsed, respecting alphanumeric, unary
    sign vs range-hyphen, decimal, comma-grouping, currency magnitude suffix,
    percentage, and identifier boundaries.
    """
    f_norm = _normalize(fact).lower()
    if not f_norm:
        return True
    t_norm = _normalize(text).lower()
    if not t_norm:
        return False

    is_currency = bool(_CURRENCY_EXACT_RE.fullmatch(f_norm))
    is_percent = bool(_PERCENT_EXACT_RE.fullmatch(f_norm))
    is_num_range = bool(_NUM_RANGE_EXACT_RE.fullmatch(f_norm))
    is_number = bool(_NUMBER_EXACT_RE.fullmatch(f_norm))
    is_date = bool(_DATE_EXACT_RE.fullmatch(f_norm))
    is_iso_date = bool(_ISO_DATE_EXACT_RE.fullmatch(f_norm))
    is_numeric_like = is_currency or is_percent or is_number or is_num_range
    has_leading_minus = f_norm.startswith("-")

    starts_alnum = _is_ascii_alnum(f_norm[0])
    ends_alnum = _is_ascii_alnum(f_norm[-1])
    t_len = len(t_norm)

    for m in re.finditer(re.escape(f_norm), t_norm):
        s, e = m.start(), m.end()
        left_char = t_norm[s - 1] if s > 0 else ""
        right_char = t_norm[e] if e < t_len else ""
        left_2 = t_norm[s - 2] if s > 1 else ""
        right_2 = t_norm[e + 1] if e + 1 < t_len else ""

        # (a) Left boundary checks
        if starts_alnum or is_currency or has_leading_minus:
            if _is_ascii_alnum(left_char):
                continue
        if is_numeric_like:
            if left_char == "-":
                # Positive currency ($999 in $500-$999 or $50M-$99M) and positive
                # percentage (20% in 10-20% or 10%-20%) may follow a range hyphen.
                range_hyphen_ok = False
                if not has_leading_minus:
                    if is_currency and (_is_ascii_alnum(left_2) or left_2 == "%"):
                        range_hyphen_ok = True
                    elif is_percent and (left_2.isdigit() or left_2 == "%"):
                        range_hyphen_ok = True
                if not range_hyphen_ok:
                    continue
            if left_char == "," and left_2.isdigit():
                continue
        if is_currency and left_char == "$":
            continue
        if (is_number or is_percent or is_num_range) and left_char in ("$", "."):
            continue
        if (is_number or is_num_range) and left_char in ("_", "/") and _is_ascii_alnum(left_2):
            continue
        if is_iso_date and left_char == "-" and left_2.isdigit():
            if not _ISO_DATE_LEFT_RANGE_RE.search(t_norm[:s]):
                continue
        if (is_date and not is_iso_date) and left_char == "/" and left_2.isdigit():
            continue
        if (not is_numeric_like) and starts_alnum and left_char == "_" and _is_ascii_alnum(left_2):
            continue

        # (b) & (c) Right boundary checks
        if is_iso_date and right_char == "t" and _ISO_TIME_TAIL_RE.match(t_norm[e:]):
            # Allow YYYY-MM-DD to match the date portion of YYYY-MM-DDTHH:MM...
            return True

        if ends_alnum or is_percent or (is_num_range and f_norm.endswith("%")):
            if _is_ascii_alnum(right_char):
                continue
        if is_numeric_like:
            if right_char == "%":
                continue
            if right_char == "." and right_2.isdigit():
                continue
            if right_char == "," and right_2.isdigit():
                continue
        if (is_number or is_num_range) and right_char in ("-", "_", "/") and _is_ascii_alnum(
            right_2
        ):
            continue
        if is_iso_date and right_char == "-" and right_2.isdigit():
            if not _ISO_DATE_RIGHT_RANGE_RE.match(t_norm[e:]):
                continue
        if (is_date and not is_iso_date) and right_char == "/" and right_2.isdigit():
            continue
        if (not is_numeric_like) and ends_alnum and right_char == "_" and _is_ascii_alnum(right_2):
            continue

        return True

    return False


def _mask_before_ranges(text: str) -> str:
    """Mask structural/composite tokens before numeric range and number extraction."""
    cleaned = _HEADING_SEC_NUM_RE.sub(r"\1", text)
    cleaned = _ORDERED_LIST_RE.sub(" ", cleaned)
    for rx in (
        _URL_RE,
        _PATH_RE,
        _ISO_TS_RE,
        _ISO_DATE_RE,
        _US_DATE_RE,
        _MONEY_RE,
        _VERSION_RE,
        _SEMVER_RE,
        _ALNUM_ID_RE,
    ):
        cleaned = rx.sub(" ", cleaned)
    return cleaned


def _extract_ranges_and_standalone_numbers(text: str) -> list[str]:
    """Extract pure numeric ranges/ratios (e.g. ``42-99``, ``10-20%``, ``9/10``)
    followed by standalone numbers without double-extracting range endpoints."""
    cleaned = _mask_before_ranges(text)
    ranges = _NUM_RANGE_RE.findall(cleaned)
    without_ranges = _NUM_RANGE_RE.sub(" ", cleaned)
    without_pcts = _PERCENT_RE.sub(" ", without_ranges)
    numbers = _NUMBER_RE.findall(without_pcts)
    return ranges + numbers


def extract_facts(source_text: str) -> list[str]:
    """Extract load-bearing facts (coverage direction) from source text."""
    norm_src = normalize_newlines(source_text)
    facts: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        v = value.strip()
        if not v:
            return
        key = _normalize(v).lower()
        if key not in seen:
            seen.add(key)
            facts.append(v)

    for block in _FENCE_BLOCK_RE.findall(norm_src):
        add(block.strip())

    scalar_text = _FENCE_BLOCK_RE.sub("\n", norm_src)

    for rx in (_ISO_DATE_RE, _US_DATE_RE, _MONEY_RE, _PERCENT_RE):
        for m in rx.findall(scalar_text):
            add(m)
    for m in _ALLCAPS_RE.findall(scalar_text):
        add(m)
    for m in _PROPER_RE.findall(scalar_text):
        add(m)
    # finditer + group(0) so we keep the whole decision LINE, not a sub-group.
    for m in _DECISION_RE.finditer(scalar_text):
        add(_normalize(m.group(0)))
    for m in _extract_ranges_and_standalone_numbers(scalar_text):
        add(m)

    return facts


def gate(source_text: str, artifact_text: str) -> dict:
    """Coverage gate: source facts absent from body outside frontmatter & ledger."""
    facts = extract_facts(source_text)
    if not facts:
        return {"missing": [], "unexplained": [], "coverage": 1.0}
    fm = parse_frontmatter(artifact_text)
    body_without_ledger, ledger_body = find_stripping_ledger(fm.body)
    missing = [f for f in facts if not whole_token_contains(f, body_without_ledger)]
    unexplained = [f for f in missing if not whole_token_contains(f, ledger_body)]
    coverage = (len(facts) - len(missing)) / len(facts)
    return {"missing": missing, "unexplained": unexplained, "coverage": coverage}


def _non_heading_lines(body: str) -> list[str]:
    """Return lines that are NOT Markdown ATX headings (fence-aware)."""
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body.splitlines():
        fence_m = _FENCE_LINE_RE.match(line)
        if fence_m:
            marker = fence_m.group(1)
            trailing = fence_m.group(2)
            is_valid_open = not (marker[0] == "`" and "`" in trailing)
            is_valid_close = (
                in_fence
                and marker[0] == fence_char
                and len(marker) >= fence_len
                and trailing.strip() == ""
            )
            if not in_fence and is_valid_open:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif is_valid_close:
                in_fence = False
                fence_char = ""
                fence_len = 0
            out.append(line)
            continue

        if not in_fence and _HEADING_LINE_RE.match(line):
            continue
        out.append(line)

    return out


def _extract_faithfulness_specifics(text: str) -> tuple[list[str], list[str]]:
    """Extract ``(critical_specifics, entity_specifics)`` from artifact text.

    Frontmatter is removed first. All post-frontmatter text (including headings,
    Stripping Ledger, and fenced code blocks) is audited for critical specifics
    (money, percentages, ISO/US dates, numeric ranges/ratios, standalone
    numerics). Markdown heading lines (outside code fences) are exempted from
    proper-noun and acronym extraction, identifier tokens (e.g. ``REQ-01``,
    ``ADR-12``) are exempted from acronym extraction, and multi-word proper
    nouns are restricted to single lines.
    """
    fm = parse_frontmatter(text)
    body = fm.body

    critical: list[str] = []
    entities: list[str] = []
    seen: set[str] = set()

    def add_to(bucket: list[str], value: str) -> None:
        v = value.strip()
        if not v:
            return
        key = _normalize(v).lower()
        if key not in seen:
            seen.add(key)
            bucket.append(v)

    for rx in (_MONEY_RE, _PERCENT_RE, _ISO_DATE_RE, _US_DATE_RE):
        for m in rx.findall(body):
            add_to(critical, m)
    for m in _extract_ranges_and_standalone_numbers(body):
        add_to(critical, m)

    non_heading_text = "\n".join(_non_heading_lines(body))
    acronym_text = _IDENTIFIER_TOKEN_RE.sub(" ", non_heading_text)
    for m in _ALLCAPS_RE.findall(acronym_text):
        add_to(entities, m)
    for m in _PROPER_RE.findall(non_heading_text):
        add_to(entities, m)

    return critical, entities


def atomic_facts(text: str) -> list[str]:
    """Short, checkable specifics for the FAITHFULNESS direction."""
    critical, entities = _extract_faithfulness_specifics(text)
    return critical + entities


def faithfulness(source_text: str, artifact_text: str) -> dict:
    """Reverse, hallucination-catching check for AGGRESSIVE distillation.

    Every atomic specific the ARTIFACT asserts (outside frontmatter) must appear
    in the SOURCE via Whole-Token Match. Returns ``{unsupported,
    unsupported_critical, score}``.
    """
    critical, entities = _extract_faithfulness_specifics(artifact_text)
    all_facts = critical + entities
    if not all_facts:
        return {"unsupported": [], "unsupported_critical": [], "score": 1.0}
    unsupported_critical = [
        f for f in critical if not whole_token_contains(f, source_text)
    ]
    unsupported_entities = [
        f for f in entities if not whole_token_contains(f, source_text)
    ]
    unsupported = unsupported_critical + unsupported_entities
    score = (len(all_facts) - len(unsupported)) / len(all_facts)
    return {
        "unsupported": unsupported,
        "unsupported_critical": unsupported_critical,
        "score": score,
    }
