from context_engine.core import chunk_lint


def test_clean_document_no_flags():
    text = "---\nid: KB-x\n---\n\n# Title\n\n## Section A\nshort body\n\n## Section B\nmore\n"
    assert chunk_lint.lint_text(text) == []


def test_missing_leading_heading():
    text = "# Title\n\nprose with no H2 before content that is real\n"
    flags = chunk_lint.lint_text(text)
    assert any(f["rule"] == "missing_leading_heading" for f in flags)


def test_oversized_section_flags_chars_and_tokens():
    big = "## Big\n" + ("x" * 4000) + "\n"
    flags = chunk_lint.lint_text(big)
    rules = {f["rule"] for f in flags}
    assert "over_chars" in rules
    assert "over_est_tokens" in rules


def test_custom_limits():
    text = "## S\n" + ("y" * 200) + "\n"
    assert chunk_lint.lint_text(text) == []
    flags = chunk_lint.lint_text(text, max_chars=50)
    assert any(f["rule"] == "over_chars" for f in flags)


def test_aligned_defaults_900_tokens_3600_chars():
    # REQ-PRF-01 / TBR-7: 900 est-tokens == 3,600 chars
    from context_engine.models import EngineConfig

    assert chunk_lint.DEFAULT_MAX_EST_TOKENS == 900
    assert chunk_lint.DEFAULT_MAX_CHARS == 3600
    cfg = EngineConfig()
    assert cfg.chunk_max_est_tokens == 900
    assert cfg.chunk_max_chars == 3600

    # Exactly 3600 chars (= 900 est-tokens) passes with 0 flags
    header = "## S\n"
    exact_ok = header + ("a" * (3600 - len(header)))
    assert len(exact_ok) == 3600
    assert chunk_lint.lint_text(exact_ok) == []

    # 3604 chars (= 901 est-tokens) triggers both over_chars and over_est_tokens
    over = header + ("a" * (3604 - len(header)))
    rules = {f["rule"] for f in chunk_lint.lint_text(over)}
    assert rules == {"over_chars", "over_est_tokens"}


def test_fenced_code_block_headings_are_ignored():
    # REQ-PRF-01: 1,000-char section with fenced ## / ### comments is 1 section, 0 flags
    filler = "word " * 150  # 750 chars
    text = (
        "---\nid: KB-fence\n---\n\n# Title\n\n"
        "## Real Section\n"
        f"{filler}\n"
        "```python\n"
        "## comment inside backtick fence\n"
        "### another comment\n"
        "x = 1\n"
        "```\n"
        "~~~bash\n"
        "## comment inside tilde fence\n"
        "echo hi\n"
        "~~~\n"
    )
    sections = chunk_lint._split_sections(text)
    # Section 0 is doc header (frontmatter + # Title), section 1 is ## Real Section
    content_sections = [s for s in sections if s[0] is not None]
    assert len(content_sections) == 1
    assert content_sections[0][0].strip() == "## Real Section"
    assert chunk_lint.lint_text(text) == []

    # LF and CRLF produce identical lint results (REQ-MNT-01A)
    assert chunk_lint.lint_text(text.replace("\n", "\r\n")) == []
