"""Shared LF/CRLF YAML frontmatter and Stripping Ledger parsing utilities.

Provides uniform frontmatter and section-boundary parsing across both LF
(``\\n``) and CRLF (``\\r\\n``) inputs, distinguishing absent frontmatter from
malformed or non-mapping YAML frontmatter so callers can enforce fail-closed
policies cleanly.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

import yaml

_OPEN_FENCE_RE = re.compile(r"^---[ \t]*\n")
_CLOSE_FENCE_RE = re.compile(r"^---[ \t]*(?:\n|\Z)", re.MULTILINE)
_RAW_SHA256_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")
_HEADING_RE = re.compile(r"^[ ]{0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE_LINE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class FrontmatterResult:
    """Structured result of parsing a Markdown document's leading frontmatter."""

    has_frontmatter: bool
    valid: bool
    data: dict[str, Any] = field(default_factory=dict)
    raw_frontmatter: str = ""
    body: str = ""
    error: Optional[str] = None


def normalize_newlines(text: str) -> str:
    """Normalize CRLF and CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_frontmatter(text: str) -> FrontmatterResult:
    """Parse leading YAML frontmatter uniformly across LF and CRLF inputs.

    * Absent frontmatter -> ``has_frontmatter=False, valid=True, data={}, body=normalized``.
    * Empty mapping frontmatter (``---\\n---\\n``) -> ``has_frontmatter=True, valid=True``.
    * Unclosed fence, YAML syntax error, or non-mapping root -> ``has_frontmatter=True,
      valid=False`` with ``raw_frontmatter`` preserved for raw-digest inspection.
    """
    norm = normalize_newlines(text)
    if norm.startswith("\ufeff"):
        norm = norm[1:]

    open_m = _OPEN_FENCE_RE.match(norm)
    if not open_m:
        return FrontmatterResult(
            has_frontmatter=False, valid=True, data={}, raw_frontmatter="", body=norm)

    rest = norm[open_m.end():]
    close_m = _CLOSE_FENCE_RE.search(rest)
    if not close_m:
        return FrontmatterResult(
            has_frontmatter=True, valid=False, data={}, raw_frontmatter=rest,
            body="", error="unclosed YAML frontmatter fence")

    raw_fm = rest[: close_m.start()]
    body = rest[close_m.end():]
    try:
        parsed = yaml.safe_load(raw_fm)
    except yaml.YAMLError as exc:
        return FrontmatterResult(
            has_frontmatter=True, valid=False, data={}, raw_frontmatter=raw_fm,
            body=body, error=f"malformed YAML frontmatter: {exc}")

    if parsed is None:
        return FrontmatterResult(
            has_frontmatter=True, valid=True, data={}, raw_frontmatter=raw_fm, body=body)
    if not isinstance(parsed, dict):
        return FrontmatterResult(
            has_frontmatter=True, valid=False, data={}, raw_frontmatter=raw_fm,
            body=body, error=f"frontmatter must be a mapping, got {type(parsed).__name__}")

    return FrontmatterResult(
        has_frontmatter=True, valid=True, data=parsed, raw_frontmatter=raw_fm, body=body)


def extract_raw_sha256s(text: str) -> set[str]:
    """Return UPPERCASE 64-hex SHA-256 digests found in raw text."""
    return {m.group(0).upper() for m in _RAW_SHA256_RE.finditer(text)}


def update_fence_state(
    line: str, in_fence: bool, fence_char: str, fence_len: int
) -> tuple[bool, bool, str, int]:
    """Update CommonMark fenced-code-block state for a single line (no trailing newline).

    Returns ``(is_fence_line, new_in_fence, new_fence_char, new_fence_len)``.
    """
    fence_m = _FENCE_LINE_RE.match(line)
    if not fence_m:
        return False, in_fence, fence_char, fence_len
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
        return True, True, marker[0], len(marker)
    if is_valid_close:
        return True, False, "", 0
    return True, in_fence, fence_char, fence_len


def find_stripping_ledger(text: str) -> tuple[str, str]:
    """Split ``text`` into ``(text_without_ledger, ledger_body)``.

    A Stripping Ledger starts at a heading line reading ``Stripping Ledger``
    (at any heading level H1-H6, case-insensitive, outside fenced code blocks)
    and runs until the next heading of equal or higher level (outside fenced
    code blocks), or end of file.

    Returns ``(normalized_text, "")`` if no Stripping Ledger heading is present.
    """
    norm = normalize_newlines(text)
    lines = norm.splitlines(keepends=True)

    in_fence = False
    fence_char = ""
    fence_len = 0

    ledger_level: Optional[int] = None
    kept_lines: list[str] = []
    ledger_lines: list[str] = []

    for line in lines:
        stripped_nl = line.rstrip("\n")
        is_fence, in_fence, fence_char, fence_len = update_fence_state(
            stripped_nl, in_fence, fence_char, fence_len
        )
        if is_fence:
            if ledger_level is not None:
                ledger_lines.append(line)
            else:
                kept_lines.append(line)
            continue

        if not in_fence:
            hm = _HEADING_RE.match(stripped_nl)
            if hm:
                level = len(hm.group(1))
                title = hm.group(2).strip().lower()
                if ledger_level is None and title == "stripping ledger":
                    ledger_level = level
                    continue
                if ledger_level is not None and level <= ledger_level:
                    ledger_level = None
                    kept_lines.append(line)
                    continue

        if ledger_level is not None:
            ledger_lines.append(line)
        else:
            kept_lines.append(line)

    return "".join(kept_lines), "".join(ledger_lines)
