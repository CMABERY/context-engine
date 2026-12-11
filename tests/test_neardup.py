from context_engine.core import neardup


def test_normalize_title_default_preserves_leading_x_and_opt_in_strips():
    # REQ-GOV-08: leading 'x' is NOT stripped unless explicitly configured
    assert neardup.normalize_title("claude-Foo Bar (2).md") == "foo bar"
    assert neardup.normalize_title("xml-spec.md") == "xml spec"
    assert neardup.normalize_title("xss-guide.md") == "xss guide"
    assert neardup.normalize_title("Plain.md") == "plain"
    # Opt-in custom prefix stripping
    assert neardup.normalize_title("xModel Spec.md", strip_prefixes=["x"]) == "model spec"

def test_shingles_and_jaccard():
    a = neardup.shingles("the quick brown fox jumps over", k=3)
    b = neardup.shingles("the quick brown fox jumps over", k=3)
    assert a == b
    assert neardup.jaccard(a, b) == 1.0
    assert neardup.jaccard(set(), set()) == 0.0


def test_find_clusters_groups_near_identical(tmp_path):
    common = " ".join(f"word{i}" for i in range(50))
    (tmp_path / "topic.md").write_text(common + " alpha", encoding="utf-8")
    (tmp_path / "topic (1).md").write_text(common + " beta", encoding="utf-8")
    (tmp_path / "unrelated.md").write_text("completely different content here",
                                           encoding="utf-8")
    clusters = neardup.find_clusters(
        [str(tmp_path / "topic.md"), str(tmp_path / "topic (1).md"),
         str(tmp_path / "unrelated.md")], threshold=0.5)
    assert len(clusters) == 1
    assert len(clusters[0]) == 2


def test_pick_canonical_default_no_x_penalty_and_opt_in_penalty(tmp_path):
    # REQ-GOV-08: zero ranking penalty on leading 'x' by default
    xml_spec = tmp_path / "xml-spec.md"
    xml_spec.write_text("x" * 100, encoding="utf-8")
    yml_spec = tmp_path / "yml-spec.md"
    yml_spec.write_text("x" * 100, encoding="utf-8")
    canonical_same, losers_same = neardup.pick_canonical([str(yml_spec), str(xml_spec)])
    # Equal size, zero x-penalty -> lexicographically smallest path ("xml-spec.md") wins
    assert canonical_same.endswith("xml-spec.md")
    assert len(losers_same) == 1

    big = tmp_path / "big.md"
    big.write_text("x" * 100, encoding="utf-8")
    small = tmp_path / "small.md"
    small.write_text("x" * 10, encoding="utf-8")
    xfile = tmp_path / "xprefixed.md"
    xfile.write_text("x" * 1000, encoding="utf-8")
    # Default: larger file wins even with leading 'x'
    canonical_def, _ = neardup.pick_canonical([str(big), str(small), str(xfile)])
    assert canonical_def.endswith("xprefixed.md")
    # Opt-in penalize_prefixes=["x"]: non-x wins over larger x-prefixed file
    canonical_opt, losers_opt = neardup.pick_canonical(
        [str(big), str(small), str(xfile)], penalize_prefixes=["x"]
    )
    assert canonical_opt.endswith("big.md")
    assert len(losers_opt) == 2


def test_shingles_lf_and_crlf_frontmatter_identical():
    # REQ-MNT-01A: CRLF frontmatter stripped identically to LF
    lf = "---\nid: KB-1\ntitle: ignore me\n---\n\nalpha beta gamma delta epsilon zeta\n"
    crlf = lf.replace("\n", "\r\n")
    assert neardup.shingles(lf, k=3) == neardup.shingles(crlf, k=3)
    assert not any("ignore" in s for s in neardup.shingles(crlf, k=3))

def test_generic_stems_excluded(tmp_path):
    (tmp_path / "README.md").write_text("a a a a a a", encoding="utf-8")
    (tmp_path / "readme.md").write_text("a a a a a a", encoding="utf-8")
    clusters = neardup.find_clusters(
        [str(tmp_path / "README.md"), str(tmp_path / "readme.md")], threshold=0.1)
    assert clusters == []


def test_neardup_run_cold_move_disambiguates_and_skips_occupied_suffix(tmp_path):
    # REQ-SEC-02: preserve list[dict] return shape with per-cluster skipped list
    import json

    from context_engine.utils import hashing

    root = tmp_path / "docs"
    cold = tmp_path / "cold"
    root.mkdir()
    cold.mkdir()
    common = " ".join(f"token{i}" for i in range(60))
    keeper = root / "topic.md"
    loser = root / "topic (1).md"
    keeper.write_text(common + " keeper extra words here\n", encoding="utf-8")
    loser.write_text(common + " loser\n", encoding="utf-8")
    loser_sha8 = hashing.sha256_file(str(loser))[:8].lower()

    # Pre-occupy cold/topic (1).md -> must disambiguate to topic (1)-<sha8>.md
    existing = cold / "topic (1).md"
    existing.write_text("ORIGINAL COLD\n", encoding="utf-8")

    mp1 = str(tmp_path / "m1.jsonl")
    plan1 = neardup.run([str(root)], str(cold), mp1, threshold=0.5, apply=True)
    assert isinstance(plan1, list) and len(plan1) == 1
    assert plan1[0]["skipped"] == []
    assert not loser.exists()
    assert existing.read_text(encoding="utf-8") == "ORIGINAL COLD\n"
    suffixed = cold / f"topic (1)-{loser_sha8}.md"
    assert suffixed.read_text(encoding="utf-8") == common + " loser\n"

    # Re-create identical-hash loser when BOTH base and suffixed are occupied -> skip collision
    suffixed.write_text("PREEXISTING SUFFIX\n", encoding="utf-8")
    loser.write_text(common + " loser\n", encoding="utf-8")
    mp2 = str(tmp_path / "m2.jsonl")
    plan2 = neardup.run([str(root)], str(cold), mp2, threshold=0.5, apply=True)
    assert isinstance(plan2, list) and len(plan2) == 1
    assert loser.exists()
    assert existing.read_text(encoding="utf-8") == "ORIGINAL COLD\n"
    assert suffixed.read_text(encoding="utf-8") == "PREEXISTING SUFFIX\n"
    assert {"src": str(loser), "reason": "collision"} in plan2[0]["skipped"]
    assert plan2[0]["dst_map"] == {}
    assert not (tmp_path / "m2.jsonl").exists() or [
        json.loads(line) for line in open(mp2, encoding="utf-8") if line.strip()
    ] == []

    # Byte-identical occupied suffixed destination also skips with reason="collision"
    suffixed.write_text(common + " loser\n", encoding="utf-8")
    plan3_dry = neardup.run(
        [str(root)], str(cold), str(tmp_path / "m3_dry.jsonl"), threshold=0.5, apply=False)
    plan3 = neardup.run(
        [str(root)], str(cold), str(tmp_path / "m3.jsonl"), threshold=0.5, apply=True)
    assert plan3_dry[0]["dst_map"] == plan3[0]["dst_map"] == {}
    assert plan3_dry[0]["skipped"] == plan3[0]["skipped"] == [
        {"src": str(loser), "reason": "collision"}
    ]
    assert loser.exists()


def test_neardup_run_skips_symlink_loser_and_escape_destination(tmp_path):
    # REQ-SEC-02A / REQ-SEC-02D on neardup cold moves
    import os

    root = tmp_path / "docs"
    cold = tmp_path / "cold"
    outside = tmp_path / "outside"
    root.mkdir()
    cold.mkdir()
    outside.mkdir()
    common = " ".join(f"word{i}" for i in range(60))

    # 1. Symlinked loser larger than regular sibling must NEVER win canonical (M2)
    #    and skipped loser must be absent from dst_map in BOTH apply=False and apply=True (M1)
    keeper = root / "alpha.md"
    keeper.write_text(common + " keeper\n", encoding="utf-8")
    ext_target = outside / "target.md"
    ext_target.write_text(common + " symlink target with lots of extra bytes\n", encoding="utf-8")
    sym_loser = root / "alpha (1).md"
    import pytest

    try:
        os.symlink(str(ext_target), str(sym_loser))
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this host")

    plan_sym_dry = neardup.run(
        [str(root)], str(cold), str(tmp_path / "msym_dry.jsonl"), threshold=0.5, apply=False)
    plan_sym = neardup.run(
        [str(root)], str(cold), str(tmp_path / "msym.jsonl"), threshold=0.5, apply=True)
    assert len(plan_sym_dry) == len(plan_sym) == 1
    assert plan_sym_dry[0]["canonical"] == plan_sym[0]["canonical"] == str(keeper)
    assert plan_sym_dry[0]["dst_map"] == plan_sym[0]["dst_map"] == {}
    assert keeper.exists()
    assert sym_loser.is_symlink() and ext_target.exists()
    assert {"src": str(sym_loser), "reason": "symlink"} in plan_sym[0]["skipped"]
    assert plan_sym_dry[0]["skipped"] == plan_sym[0]["skipped"]

    # 2. Destination subdir symlink escaping cold_dir -> skipped with reason="escape"
    sub = root / "sub"
    sub.mkdir()
    (sub / "beta.md").write_text(common + " keeper extra tokens here\n", encoding="utf-8")
    beta_loser = sub / "beta (1).md"
    beta_loser.write_text(common + " loser\n", encoding="utf-8")
    os.symlink(str(outside), str(cold / "sub"))
    plan_esc_dry = neardup.run(
        [str(root)], str(cold), str(tmp_path / "mesc_dry.jsonl"), threshold=0.5, apply=False)
    plan_esc = neardup.run(
        [str(root)], str(cold), str(tmp_path / "mesc.jsonl"), threshold=0.5, apply=True)
    beta_dry = [e for e in plan_esc_dry if e["canonical"].endswith("beta.md")][0]
    beta_app = [e for e in plan_esc if e["canonical"].endswith("beta.md")][0]
    assert beta_dry["dst_map"] == beta_app["dst_map"] == {}
    assert beta_loser.exists()
    assert not (outside / "beta (1).md").exists()
    assert {"src": str(beta_loser), "reason": "escape"} in beta_app["skipped"]
    assert beta_dry["skipped"] == beta_app["skipped"]
