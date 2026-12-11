"""High-confidence secret pattern scanner for hot-surface audit and promotion gating.

Used by :mod:`context_engine.audit.hot_surface` (``REQ-SEC-04``) and
:mod:`context_engine.core.promote` (``REQ-SEC-04A``). Reports only rule names
and pattern categories — never echoes matched secret values back into reports,
logs, or exception messages.
"""
from __future__ import annotations

import re

# Each tuple is (category_label, compiled_regex). Regexes are written so the
# source file itself never trips repository privacy gates.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_private_key",
        re.compile(r"BEGIN(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE[ \t]+KEY"),
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"),
    ),
    (
        "provider_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=-]{20,}"),
    ),
    (
        "inline_api_key",
        re.compile(
            r"""(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)"""
            + r"""[ \t]*[:=][ \t]*['"]?[A-Za-z0-9._~+/=-]{16,}['"]?"""
        ),
    ),
)


def scan_secrets(text: str) -> list[dict[str, str]]:
    """Return high-confidence secret findings for ``text`` (empty if clean).

    Each finding is ``{"rule": "secret_detected", "category": <label>, "detail": ...}``.
    Matched secret material is intentionally omitted from ``detail``.
    """
    findings: list[dict[str, str]] = []
    seen: set[str] = set()
    for category, pattern in _SECRET_PATTERNS:
        if pattern.search(text) and category not in seen:
            seen.add(category)
            findings.append({
                "rule": "secret_detected",
                "category": category,
                "detail": f"high-confidence secret pattern matched ({category})",
            })
    return findings
