from context_engine.core import noloss


def test_gate_full_coverage():
    source = "We DECIDED to spend $500 on 12/31/2024."
    artifact = "Summary: we DECIDED to spend $500 on 12/31/2024."
    r = noloss.gate(source, artifact)
    assert r["coverage"] == 1.0
    assert r["missing"] == []
    assert r["unexplained"] == []


def test_gate_reports_missing():
    source = "Budget is $500 and the codename is PROJECTX."
    artifact = "We discussed the budget briefly."
    r = noloss.gate(source, artifact)
    assert r["coverage"] < 1.0
    assert any("$500" in m or "PROJECTX" in m for m in r["missing"])
    assert r["unexplained"] == r["missing"]


def test_gate_empty_source_is_full():
    r = noloss.gate("", "anything")
    assert r["coverage"] == 1.0
    assert r["unexplained"] == []


def test_gate_ledger_explains_omission_without_inflating_coverage():
    # REQ-GOV-01 / REQ-GOV-01A: 2 facts (5 and $100), body keeps $100, ledger notes 5
    source = "Count is 5 and cost is $100."
    artifact = (
        "---\nid: KB-1\ntype: reference-note\n---\n\n"
        "# Note\n\n## Details\nCost is $100.\n\n"
        "## Stripping Ledger\nDropped value 5.\n"
    )
    r = noloss.gate(source, artifact)
    assert r["coverage"] == 0.5
    assert r["missing"] == ["5"]
    assert r["unexplained"] == []


def test_gate_whole_token_boundaries_numbers_currency_percentages():
    # 5 must not match 2025 or 15; $100 must not match $1000 or $100.50; 10% != 110%
    r_num = noloss.gate("Count is 5.", "## Body\nRecorded in 2025.\n")
    assert r_num["coverage"] == 0.0
    assert r_num["missing"] == ["5"]

    r_ledger = noloss.gate(
        "Count is 5.",
        "## Body\nSummary only.\n\n## Stripping Ledger\nDropped 15 minor figures.\n",
    )
    assert r_ledger["missing"] == ["5"]
    assert r_ledger["unexplained"] == ["5"]

    r_sym_ok = noloss.gate(
        "Price $100 and margin 10%.",
        "## Body\nCost is $100 (up 10%).\n",
    )
    assert r_sym_ok["coverage"] == 1.0

    r_sym_bad = noloss.gate(
        "Price $100 and margin 10%.",
        "## Body\nCost is $1000 or $100.50 (up 110%).\n",
    )
    assert r_sym_bad["coverage"] == 0.0
    assert "$100" in r_sym_bad["missing"]
    assert "10%" in r_sym_bad["missing"]


def test_gate_sibling_h3_after_h3_stripping_ledger_counts_as_body():
    source = "Count is 5 and cost is $100."
    artifact = (
        "# Doc\n\n"
        "### Stripping Ledger\nDropped value 5.\n\n"
        "### Findings\nCost is $100.\n"
    )
    r = noloss.gate(source, artifact)
    assert r["coverage"] == 0.5
    assert r["missing"] == ["5"]
    assert r["unexplained"] == []


def test_faithfulness_catches_fabrication():
    source = "We spent $500."
    artifact = "We spent $500 and also $999."
    r = noloss.faithfulness(source, artifact)
    assert "$999" in r["unsupported"]
    assert "$999" in r["unsupported_critical"]
    assert r["score"] < 1.0


def test_faithfulness_clean():
    source = "We spent $500 on PROJECTX."
    artifact = "Spent $500 on PROJECTX."
    r = noloss.faithfulness(source, artifact)
    assert r["score"] == 1.0
    assert r["unsupported"] == []
    assert r["unsupported_critical"] == []


def test_faithfulness_strips_frontmatter_and_exempts_heading_nouns_and_acronyms():
    sha = "A" * 64
    source = "We adopted the plan with $500 budget on 2026-07-01."
    artifact = (
        f"---\nid: KB-1\ntype: decision-record\nsources:\n  - sha256: {sha}\n---\n\n"
        "# Decision Summary\n\n"
        "## Executive Summary\nWe adopted the plan with $500 budget on 2026-07-01.\n\n"
        "## API Overview\nDetails retained.\n\n"
        "## Stripping Ledger\nDropped boilerplate.\n"
    )
    r = noloss.faithfulness(source, artifact)
    assert r["unsupported"] == []
    assert r["unsupported_critical"] == []
    assert r["score"] == 1.0


def test_faithfulness_catches_invented_amounts_in_headings_and_ledger():
    source = "We spent $500."
    art_heading = "## API Overview — $999 Cap\nWe spent $500.\n"
    r1 = noloss.faithfulness(source, art_heading)
    assert "$999" in r1["unsupported"]
    assert "$999" in r1["unsupported_critical"]
    assert "API" not in r1["unsupported"]
    assert "Overview" not in r1["unsupported"]

    art_ledger = "## Notes\nWe spent $500.\n\n## Stripping Ledger\nDropped $999 estimate.\n"
    r2 = noloss.faithfulness(source, art_ledger)
    assert "$999" in r2["unsupported"]
    assert "$999" in r2["unsupported_critical"]


def test_faithfulness_discriminates_numbers_dates_list_markers_and_versions():
    # Fabricated ISO date, standalone number, and whole-token 5 vs 2025/15
    src_bad = "Released in 2025 with 15 items."
    r_bad = noloss.faithfulness(
        src_bad, "## Summary\nReleased on 2026-07-01 with 42 tests and 5 issues.\n")
    for tok in ("2026-07-01", "42", "5"):
        assert tok in r_bad["unsupported"]
        assert tok in r_bad["unsupported_critical"]
    assert r_bad["score"] < 1.0

    # Discriminating passing fixture: 1., 2., ## 1., v0.5, KB-1, REQ-01 are ABSENT from source
    src_ok = "Published release notes on 2026-07-01."
    art_ok = (
        "## 1. Release Notes\n"
        "1. Shipped v0.5 on 2026-07-01.\n"
        "2. Tracked as KB-1 and REQ-01 (ADR-12).\n\n"
        "## Stripping Ledger\nDropped chatter.\n"
    )
    r_ok = noloss.faithfulness(src_ok, art_ok)
    assert r_ok["unsupported"] == []
    assert r_ok["unsupported_critical"] == []
    assert r_ok["score"] == 1.0


def test_verbatim_self_consistency_ranges_ratios_paths_timestamps_and_backtracking():
    # Regression for B1: verbatim text must always score 1.0 in gate() and faithfulness()
    samples = [
        "Ports 80-443 are open.",
        "Score 9/10.",
        "Date: 2026-07-01T00:00:00Z.",
        "Path: /api/v1/items/42/details.",
        "URL: https://example.com/2026/07/01/post-123.",
        "Window: 2026-07-01/2026-07-02.",
        "Window: 2026-07-01-2026-08-02.",
        "Budget is $500-$999 and ceiling is $50M ($100k, $2B) with 10-20% growth (42-99 items).",
        "Range $50M-$99M and 10%-20%.",
        "Log at /var/log/2026-07-01/42 failed.",
        "See https://example.com/blog/2026-07-01/42 for details.",
        "Price page https://shop.example.com/$100/42 works.",
        "Price $100.5a and count 1,000a.",
        "Delta was -5, profit -$500, growth -10%.",
        "- $500 bullet\n- 5 items\n- 10% margin",
    ]
    for sample in samples:
        g = noloss.gate(sample, f"## Body\n{sample}\n")
        assert g["coverage"] == 1.0, (sample, g)
        assert g["missing"] == [], (sample, g)
        f = noloss.faithfulness(sample, f"## Body\n{sample}\n")
        assert f["score"] == 1.0, (sample, f)
        assert f["unsupported"] == [], (sample, f)
        assert f["unsupported_critical"] == [], (sample, f)


def test_whole_token_comma_percent_currency_identifier_and_sign_boundaries():
    # Regressions for B2 and M5
    assert noloss.whole_token_contains("100%", "growth was 1,100%") is False
    assert noloss.whole_token_contains("$100", "cost $100%") is False
    assert noloss.whole_token_contains("10", "10-ABC") is False
    assert noloss.whole_token_contains("10", "10/ABC") is False

    # Comma-grouped percentage must not satisfy ungrouped percentage
    r_pct = noloss.faithfulness("growth was 1,100%", "## S\ngrowth was 100%\n")
    assert "100%" in r_pct["unsupported_critical"]
    g_pct = noloss.gate("margin 100%", "## S\nmargin 1,100%\n")
    assert "100%" in g_pct["missing"]

    # Negative sign flips must be caught in BOTH directions
    assert "-$500" in noloss.faithfulness(
        "Profit was $500.", "Profit was -$500.")["unsupported_critical"]
    assert "$500" in noloss.faithfulness(
        "Profit was -$500.", "Profit was $500.")["unsupported_critical"]
    assert "5" in noloss.faithfulness(
        "Delta was -5.", "Delta was 5.")["unsupported_critical"]
    assert "-5" in noloss.faithfulness(
        "Delta was 5.", "Delta was -5.")["unsupported_critical"]
    assert "-10%" in noloss.faithfulness(
        "Growth was 10%.", "Growth was -10%.")["unsupported_critical"]
    assert "10%" in noloss.faithfulness(
        "Growth was -10%.", "Growth was 10%.")["unsupported_critical"]


def test_faithfulness_audits_critical_claims_inside_backtick_and_tilde_code_fences():
    # Regression for B3: code fences must not bypass critical claim faithfulness
    source = "We spent $500."
    for fence in ("```", "~~~"):
        artifact = (
            f"## S\n{fence}\nWe spent $999 on 2026-07-01.\n{fence}\n\n"
            "## Stripping Ledger\nDropped chatter.\n"
        )
        r = noloss.faithfulness(source, artifact)
        assert "$999" in r["unsupported_critical"]
        assert "2026-07-01" in r["unsupported_critical"]
        assert r["score"] < 1.0


def test_ranges_and_magnitude_currency_caught_in_faithfulness_and_coverage():
    # Regression for PR #1 Blocker: currency ranges, scaled currency, percent/num/ISO ranges
    src = "Budget is $500."
    art = (
        "## Summary\n"
        "Budget is $500-$999 and ceiling is $50M ($100k, $2B) "
        "with 10-20% growth (42-99 items).\n"
    )
    r = noloss.faithfulness(src, art)
    for tok in ("$999", "$50M", "$100k", "$2B", "20%", "10-20%", "42-99"):
        assert tok in r["unsupported_critical"], (tok, r)
    assert r["score"] < 1.0

    # Coverage catches dropped right-hand currency in range
    g = noloss.gate("Range $500-$999.", "## Body\nOnly $500.\n")
    assert "$999" in g["missing"]
    assert g["coverage"] < 1.0

    # ISO hyphenated date range catches fabricated end date
    r_iso = noloss.faithfulness(
        "Date 2026-07-01.", "## S\nWindow 2026-07-01-2026-08-02.\n")
    assert "2026-08-02" in r_iso["unsupported_critical"]
    assert r_iso["score"] < 1.0

    # Scaled currency boundary: $50 must not match $50M
    assert noloss.whole_token_contains("$50", "budget $50M") is False
    assert noloss.whole_token_contains("$50M", "budget $50") is False
    assert noloss.whole_token_contains("-$999", "budget $500-$999") is False
