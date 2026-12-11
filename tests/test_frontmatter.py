"""Tests for the shared LF/CRLF frontmatter and Stripping Ledger parser."""
from context_engine.utils.frontmatter import (
    extract_raw_sha256s,
    find_stripping_ledger,
    parse_frontmatter,
)


def test_parse_frontmatter_lf_and_crlf_identical():
    lf = "---\nid: KB-1\nadmissibility: proprietary\n---\n\n# Title\n\n## Section\nBody.\n"
    crlf = lf.replace("\n", "\r\n")

    r_lf = parse_frontmatter(lf)
    r_crlf = parse_frontmatter(crlf)

    assert r_lf.has_frontmatter is True and r_lf.valid is True
    assert r_crlf.has_frontmatter is True and r_crlf.valid is True
    assert r_lf.data == r_crlf.data == {"id": "KB-1", "admissibility": "proprietary"}
    assert r_lf.body == r_crlf.body


def test_parse_frontmatter_absent_is_valid_empty():
    r = parse_frontmatter("# Plain doc\n\nNo frontmatter here.\n")
    assert r.has_frontmatter is False
    assert r.valid is True
    assert r.data == {}
    assert "# Plain doc" in r.body


def test_parse_frontmatter_malformed_yaml_is_invalid_with_raw_block():
    sha = "a1" * 32
    text = f"---\nid: [unclosed\nsources:\n  - sha256: {sha}\n---\n\n# Body\n"
    r = parse_frontmatter(text)
    assert r.has_frontmatter is True
    assert r.valid is False
    assert r.error is not None
    assert extract_raw_sha256s(r.raw_frontmatter) == {sha.upper()}


def test_parse_frontmatter_unclosed_and_non_mapping_are_invalid():
    unclosed = "---\nid: KB-1\n# forgot closing fence\n"
    r1 = parse_frontmatter(unclosed)
    assert r1.has_frontmatter is True
    assert r1.valid is False

    non_map = "---\n- just\n- a list\n---\n\n# Body\n"
    r2 = parse_frontmatter(non_map)
    assert r2.has_frontmatter is True
    assert r2.valid is False


def test_find_stripping_ledger_stops_at_equal_or_higher_heading_lf_and_crlf():
    body = (
        "# Doc\n\n"
        "## Overview\nKept body fact $100.\n\n"
        "### Stripping Ledger\nDropped value 5.\n\n"
        "#### Ledger Subnote\nStill inside H3 ledger.\n\n"
        "### Findings\nSibling H3 must remain outside ledger.\n\n"
        "## Appendix\nHigher H2 must remain outside ledger.\n"
    )
    for variant in (body, body.replace("\n", "\r\n")):
        without_ledger, ledger = find_stripping_ledger(variant)
        assert "Dropped value 5." in ledger
        assert "Still inside H3 ledger." in ledger
        assert "Sibling H3 must remain outside ledger." not in ledger
        assert "Higher H2 must remain outside ledger." not in ledger
        assert "Kept body fact $100." in without_ledger
        assert "Sibling H3 must remain outside ledger." in without_ledger
        assert "Higher H2 must remain outside ledger." in without_ledger
        assert "Dropped value 5." not in without_ledger


def test_find_stripping_ledger_ignores_fenced_headings():
    body = (
        "## Stripping Ledger\n"
        "Dropped items:\n"
        "```markdown\n"
        "## Fake Heading Inside Fence\n"
        "```\n"
        "Dropped note after fence.\n\n"
        "## Real Next Section\nOutside ledger.\n"
    )
    without_ledger, ledger = find_stripping_ledger(body)
    assert "Dropped note after fence." in ledger
    assert "Outside ledger." not in ledger
    assert "Outside ledger." in without_ledger
    assert "Dropped note after fence." not in without_ledger


def test_find_stripping_ledger_handles_inline_triple_backticks_and_indented_headings():
    # Regression for M4: inline ```code``` on a single line must not open a fence
    body = (
        "## Body\n"
        "```inline code``` on one line.\n\n"
        "  ## Stripping Ledger\n"
        "Dropped value 5.\n"
    )
    without_ledger, ledger = find_stripping_ledger(body)
    assert "Dropped value 5." in ledger
    assert "Dropped value 5." not in without_ledger
    assert "```inline code```" in without_ledger
