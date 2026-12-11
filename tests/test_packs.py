import hashlib
import json
import os

import pytest

from context_engine.core import provenance
from context_engine.models import EngineConfig, PackRequest, QmdConfig
from context_engine.packs import templates
from context_engine.packs.compiler import compile_pack, render_pack
from context_engine.utils import hashing, manifests

_SECTIONS = ["## Objective", "## Role", "## Task", "## Included hot artifacts",
             "## Cold evidence", "## Exclusions", "## Assumptions", "## Risks",
             "## Verification requirements", "## Next action"]


def test_render_pack_has_all_sections():
    md = render_pack(project="P", role="execution", task="do X", objective="O",
                     hot=[{"path": "hot/a.md", "score": 0.9}], cold=[],
                     exclusions=["no corpus"], assumptions=["a1"], risks=["r1"])
    for sec in _SECTIONS:
        assert sec in md
    assert "# Context Pack — P / execution" in md


def test_execution_role_omits_cold_and_renders_cold_reason():
    spec = templates.get_role("execution")
    md = render_pack(project="P", role="execution", task="t", objective="o",
                     hot=[], cold=[{"path": "cold/x.md", "score": 0.5}],
                     exclusions=[], assumptions=[], risks=[])
    assert "Omitted" in md
    assert spec.cold_reason in md


def test_verification_role_includes_cold_renders_cold_reason_and_full_sha():
    spec = templates.get_role("verification")
    full_sha = "A" * 64
    md = render_pack(project="P", role="verification", task="t", objective="o",
                     hot=[], cold=[{"path": "cold/x.md", "score": 0.5,
                                    "sha256": full_sha}],
                     exclusions=[], assumptions=[], risks=[])
    assert "cold/x.md" in md
    assert "Cold evidence (1)" in md
    assert spec.cold_reason in md
    assert f"`{full_sha}`" in md


def test_render_pack_is_byte_deterministic():
    # REQ-PCK-06
    kwargs = dict(
        project="P", role="verification", task="check", objective="O",
        hot=[{"path": "qmd://hot/a.md", "score": 0.9, "sha256": "B" * 64}],
        cold=[{"path": "qmd://cold/b.md", "score": 0.5, "sha256": "C" * 64}],
        exclusions=["e1"], assumptions=["a1"], risks=["r1"], weak_hot=True,
    )
    first = render_pack(**kwargs)
    second = render_pack(**kwargs)
    assert hashlib.sha256(first.encode("utf-8")).hexdigest() == (
        hashlib.sha256(second.encode("utf-8")).hexdigest()
    )


def test_compile_pack_uses_injected_recall_and_caps_hot():
    hits = [{"path": f"hot/{i}.md", "score": 0.9 - i * 0.01} for i in range(10)]
    req = PackRequest(project="P", role="execution", task="t", max_hot=3)
    md = compile_pack(req, recall_results={"hot": hits, "cold": [], "weak_hot": False})
    assert "Included hot artifacts (3)" in md
    assert "hot/0.md" in md
    assert "hot/4.md" not in md


def test_compile_pack_weak_hot_adds_risk():
    req = PackRequest(project="P", role="research", task="t")
    md = compile_pack(req, recall_results={"hot": [], "cold": [], "weak_hot": True})
    assert "Hot recall was weak" in md


def test_research_role_surfaces_cold_via_compile():
    req = PackRequest(project="P", role="research", task="t", max_cold=2)
    cold = [{"path": "cold/a.md", "score": 0.6}, {"path": "cold/b.md", "score": 0.5}]
    md = compile_pack(req, recall_results={"hot": [], "cold": cold, "weak_hot": False})
    assert "cold/a.md" in md and "cold/b.md" in md


def test_synthesis_role_renders_authoring_guidance():
    md = compile_pack(
        PackRequest(project="P", role="synthesis", task="write design memo"),
        recall_results={"hot": [], "cold": [], "weak_hot": False})

    assert "/ synthesis" in md
    assert "authoring a high-signal synthesis" in md
    assert "cite each claim" in md


def test_compile_pack_filters_hits_above_admissibility_with_redacted_aggregate_counts():
    # REQ-PCK-02 / REQ-PCK-03: aggregate count per tier only, zero leaked paths/labels
    req = PackRequest(project="P", role="research", task="t", max_admissibility="internal")
    hot = [
        {"path": "hot/public.md", "score": 0.9, "admissibility": "public"},
        {"path": "hot/private.md", "score": 0.8, "admissibility": "private"},
    ]
    cold = [
        {"path": "cold/internal.md", "score": 0.7, "admissibility": "internal"},
        {"path": "cold/proprietary.md", "score": 0.6, "admissibility": "proprietary"},
    ]

    md = compile_pack(
        req, recall_results={"hot": hot, "cold": cold, "weak_hot": False})

    assert "hot/public.md" in md
    assert "cold/internal.md" in md
    assert "hot/private.md" not in md
    assert "cold/proprietary.md" not in md
    assert "proprietary" not in md
    assert "1 hot hit(s) excluded by admissibility or hydration policy" in md
    assert "1 cold hit(s) excluded by admissibility or hydration policy" in md


def test_compile_pack_unlabeled_defaults_internal_and_unrecognized_excludes_at_proprietary():
    # REQ-PCK-02 / REQ-PCK-02B
    hits = [
        {"path": "hot/public.md", "score": 0.9, "admissibility": "public"},
        {"path": "hot/missing.md", "score": 0.8},
        {"path": "hot/null.md", "score": 0.7, "admissibility": None},
        {"path": "hot/empty.md", "score": 0.6, "admissibility": ""},
        {"path": "hot/unknown.md", "score": 0.5, "admissibility": "secret"},
    ]

    public_md = compile_pack(
        PackRequest(project="P", role="research", task="t",
                    max_admissibility="public"),
        recall_results={"hot": hits, "cold": [], "weak_hot": False})
    assert "hot/public.md" in public_md
    for excluded in ("hot/missing.md", "hot/null.md", "hot/empty.md", "hot/unknown.md"):
        assert excluded not in public_md
    assert "4 hot hit(s) excluded by admissibility or hydration policy" in public_md

    internal_md = compile_pack(
        PackRequest(project="P", role="research", task="t",
                    max_admissibility="internal"),
        recall_results={"hot": hits, "cold": [], "weak_hot": False})
    assert "hot/public.md" in internal_md
    assert "hot/missing.md" in internal_md
    assert "hot/null.md" in internal_md
    assert "hot/empty.md" not in internal_md
    assert "hot/unknown.md" not in internal_md
    assert "2 hot hit(s) excluded by admissibility or hydration policy" in internal_md

    # Even at proprietary, empty and unknown labels MUST be excluded unconditionally
    prop_md = compile_pack(
        PackRequest(project="P", role="research", task="t",
                    max_admissibility="proprietary"),
        recall_results={"hot": hits, "cold": [], "weak_hot": False})
    assert "hot/empty.md" not in prop_md
    assert "hot/unknown.md" not in prop_md
    assert "2 hot hit(s) excluded by admissibility or hydration policy" in prop_md


def test_compile_pack_rejects_invalid_and_empty_ceiling_before_recall():
    # REQ-SEC-01
    calls = []

    def spy_runner(args):
        calls.append(args)
        return "[]"

    for bad in ("publci", "", "   ", "secret"):
        with pytest.raises(ValueError):
            compile_pack(
                PackRequest(project="P", role="execution", task="t",
                            max_admissibility=bad),
                recall_runner=spy_runner,
            )
    assert calls == []

    # Uppercase PUBLIC normalizes to public cleanly
    md = compile_pack(
        PackRequest(project="P", role="execution", task="t",
                    max_admissibility="PUBLIC"),
        recall_results={
            "hot": [
                {"path": "hot/pub.md", "score": 0.9, "admissibility": "public"},
                {"path": "hot/int.md", "score": 0.8, "admissibility": "internal"},
            ],
            "cold": [],
            "weak_hot": False,
        },
    )
    assert "hot/pub.md" in md
    assert "hot/int.md" not in md


def test_compile_pack_execution_role_skips_cold_recall():
    # REQ-PCK-04
    calls = []

    def spy_runner(args):
        calls.append(args)
        return "[]"

    compile_pack(
        PackRequest(project="P", role="execution", task="do x"),
        recall_runner=spy_runner,
    )
    assert len(calls) == 1
    assert "--index" not in calls[0]


def test_compile_pack_live_hydration_inheritance_redaction_and_provenance(
    tmp_path, capsys,
):
    # REQ-PCK-01, 01B, 02, 02A, 02B, 02C, 03, 04A end-to-end through qmd_adapter.recall
    hot_root = tmp_path / "_hot"
    cold_root = tmp_path / "_cold"
    (hot_root / "reference").mkdir(parents=True)
    cold_root.mkdir(parents=True)

    # (g) Readable cold original lacking frontmatter, zero citing hot artifacts
    cold_unlinked = cold_root / "unlinked.md"
    cold_unlinked.write_text("Raw unlinked cold note.\n", encoding="utf-8")
    sha_cold_unlinked = hashing.sha256_file(str(cold_unlinked))

    # (g2) Readable feed-evidence@1 JSON file with zero citing hot artifacts -> internal
    cold_feed = cold_root / "feed.json"
    cold_feed.write_text(
        json.dumps({"schema": "context-engine/feed-evidence@1", "body": "ok"}),
        encoding="utf-8",
    )
    sha_cold_feed = hashing.sha256_file(str(cold_feed))

    # (h) Readable cold original lacking frontmatter cited by proprietary hot artifact
    cold_secret_orig = cold_root / "secret-orig.md"
    cold_secret_orig.write_text("Raw merger terms.\n", encoding="utf-8")
    sha_cold_secret = hashing.sha256_file(str(cold_secret_orig))

    # (a) internal LF hot file
    hot_int = hot_root / "reference" / "internal-ok.md"
    hot_int.write_text(
        "---\nid: KB-INT-1\nadmissibility: internal\n---\n\n# OK\n\n## S\nBody.\n",
        encoding="utf-8",
    )
    sha_hot_int = hashing.sha256_file(str(hot_int))

    # (b) proprietary LF hot file citing (h)
    hot_prop_lf = hot_root / "reference" / "secret-merger-plan.md"
    hot_prop_lf.write_text(
        f"---\nid: KB-SECRET-1\nadmissibility: proprietary\n"
        f"sources:\n  - sha256: {sha_cold_secret}\n---\n\n# Merger\n\n## S\nSecret.\n",
        encoding="utf-8",
    )
    sha_hot_prop = hashing.sha256_file(str(hot_prop_lf))

    # (c) proprietary CRLF hot file
    hot_prop_crlf = hot_root / "reference" / "secret-crlf.md"
    hot_prop_crlf.write_bytes(
        (
            "---\nid: KB-SECRET-2\nadmissibility: proprietary\n---\n\n"
            "# Secret CRLF\n\n## S\nBody.\n"
        ).replace("\n", "\r\n").encode("utf-8")
    )

    # (d) malformed YAML hot file
    hot_bad_yaml = hot_root / "reference" / "broken-yaml.md"
    hot_bad_yaml.write_text(
        "---\nid: [unclosed\nadmissibility: proprietary\n---\n\n# Broken\n",
        encoding="utf-8",
    )

    # Build a real provenance INDEX so we prove full 64-hex round-trip via provenance.resolve
    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir()
    mp = str(manifests_dir / "m.jsonl")
    for p, sha in (
        (hot_int, sha_hot_int),
        (cold_unlinked, sha_cold_unlinked),
        (cold_feed, sha_cold_feed),
    ):
        manifests.append(
            mp, op="promote", src_abs=str(p), dst_abs=str(p),
            sha256=sha, size_bytes=p.stat().st_size, reason="test", stage="test",
        )
    index_db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), index_db)

    hot_payload = json.dumps([
        {"file": "qmd://hot/reference/internal-ok.md", "score": 0.95},
        {"file": "qmd://hot/reference/secret-merger-plan.md", "score": 0.90},
        {"file": "qmd://hot/reference/secret-crlf.md", "score": 0.85},
        {"file": "qmd://hot/reference/broken-yaml.md", "score": 0.80},
        {"file": "qmd://unmapped/ghost.md", "score": 0.75},
        {"file": "qmd://hot/reference/deleted.md", "score": 0.70},
    ])
    cold_payload = json.dumps([
        {"file": "qmd://cold/unlinked.md?index=cold", "score": 0.80},
        {"file": "qmd://cold/feed.json?index=cold", "score": 0.75},
        {"file": "qmd://cold/secret-orig.md?index=cold", "score": 0.70},
    ])

    def fake_runner(args):
        return cold_payload if "--index" in args else hot_payload

    cfg = EngineConfig(
        hot_root=str(hot_root),
        qmd=QmdConfig(collection_roots={"hot": str(hot_root), "cold": str(cold_root)}),
    )
    md = compile_pack(
        PackRequest(
            project="Demo", role="research", task="audit merger",
            max_hot=10, max_cold=10, max_admissibility="internal",
        ),
        config=cfg,
        recall_runner=fake_runner,
    )
    captured = capsys.readouterr()

    # Included items carry full 64-hex uppercase digests that round-trip via provenance.resolve
    assert "qmd://hot/reference/internal-ok.md" in md
    assert f"`{sha_hot_int}`" in md
    assert provenance.resolve(index_db, sha_hot_int)["path"] == str(hot_int)

    assert "qmd://cold/unlinked.md?index=cold" in md
    assert f"`{sha_cold_unlinked}`" in md
    assert provenance.resolve(index_db, sha_cold_unlinked)["path"] == str(cold_unlinked)

    assert "qmd://cold/feed.json?index=cold" in md
    assert f"`{sha_cold_feed}`" in md

    # Excluded hot (5) and cold (1) reported solely as combined aggregate counts
    assert "5 hot hit(s) excluded by admissibility or hydration policy" in md
    assert "1 cold hit(s) excluded by admissibility or hydration policy" in md

    # Zero leak across pack, stdout, stderr (REQ-PCK-03)
    combined_output = md + captured.out + captured.err
    for forbidden in (
        "secret-merger-plan",
        "KB-SECRET-1",
        sha_hot_prop,
        "secret-crlf",
        "KB-SECRET-2",
        "broken-yaml",
        "unmapped/ghost",
        "deleted.md",
        "secret-orig",
        sha_cold_secret,
        "proprietary",
    ):
        assert forbidden not in combined_output


def test_compile_pack_cold_inheritance_unlabeled_hot_malformed_yaml_and_unset_hot_root(
    tmp_path,
):
    # REQ-PCK-02A Check #2, REQ-PCK-02B, REQ-PCK-02C Checks #1 & #2
    hot_root = tmp_path / "_hot"
    cold_root = tmp_path / "_cold"
    (hot_root / "reference").mkdir(parents=True)
    cold_root.mkdir(parents=True)

    # Cold file labeled public, cited by an UNLABELED hot artifact -> inherits internal
    cold_pub = cold_root / "pub.md"
    cold_pub.write_text("---\nadmissibility: public\n---\n\nPublic cold.\n", encoding="utf-8")
    sha_pub = hashing.sha256_file(str(cold_pub))
    (hot_root / "reference" / "unlabeled_citer.md").write_text(
        f"---\nid: KB-1\nsources:\n  - sha256: {sha_pub}\n---\n\n# U\n\n## S\nBody.\n",
        encoding="utf-8",
    )

    # Cold file cited inside RAW frontmatter of a MALFORMED-YAML hot file -> tainted
    cold_tainted_yaml = cold_root / "tainted_yaml.md"
    cold_tainted_yaml.write_text("Tainted via broken hot YAML.\n", encoding="utf-8")
    sha_tainted_yaml = hashing.sha256_file(str(cold_tainted_yaml))
    (hot_root / "reference" / "broken_citer.md").write_text(
        f"---\nid: [bad\nsources:\n  - sha256: {sha_tainted_yaml.lower()}\n---\n\nBody.\n",
        encoding="utf-8",
    )

    # Cold file cited by parsed hot artifact with unrecognized admissibility -> tainted
    cold_tainted_lbl = cold_root / "tainted_lbl.md"
    cold_tainted_lbl.write_text("Tainted via unknown hot label.\n", encoding="utf-8")
    sha_tainted_lbl = hashing.sha256_file(str(cold_tainted_lbl))
    (hot_root / "reference" / "unknown_lbl_citer.md").write_text(
        f"---\nid: KB-2\nadmissibility: unknown\n"
        f"sources:\n  - sha256: {sha_tainted_lbl}\n---\n\nBody.\n",
        encoding="utf-8",
    )

    # Unrelated readable cold file -> remains admissible even with broken_citer.md present
    cold_unrelated = cold_root / "unrelated.md"
    cold_unrelated.write_text("Unrelated cold file.\n", encoding="utf-8")
    sha_unrelated = hashing.sha256_file(str(cold_unrelated))

    # Traversal / out-of-root symlink inside hot collection
    outside = tmp_path / "outside.md"
    outside.write_text("---\nadmissibility: public\n---\nOutside.\n", encoding="utf-8")
    escape_link = hot_root / "reference" / "escape.md"
    try:
        os.symlink(str(outside), str(escape_link))
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this host")
    cfg = EngineConfig(
        hot_root=str(hot_root),
        qmd=QmdConfig(collection_roots={"hot": str(hot_root), "cold": str(cold_root)}),
    )

    # 1. Public pack: cold_pub inherited internal from unlabeled hot -> excluded!
    def runner_pub(args):
        if "--index" in args:
            return json.dumps([{"file": "qmd://cold/pub.md?index=cold", "score": 0.9}])
        return json.dumps([
            {"file": "qmd://hot/reference/escape.md", "score": 0.9},
            {"file": "qmd://hot/../../outside.md", "score": 0.8},
        ])

    md_pub = compile_pack(
        PackRequest(project="P", role="verification", task="t", max_admissibility="public"),
        config=cfg, recall_runner=runner_pub,
    )
    assert "pub.md" not in md_pub
    assert "outside.md" not in md_pub
    assert "escape.md" not in md_pub
    assert "2 hot hit(s) excluded by admissibility or hydration policy" in md_pub
    assert "1 cold hit(s) excluded by admissibility or hydration policy" in md_pub

    # 2. Proprietary pack: tainted_yaml and tainted_lbl STILL excluded, unrelated stays included
    def runner_taint(args):
        if "--index" in args:
            return json.dumps([
                {"file": "qmd://cold/tainted_yaml.md?index=cold", "score": 0.9},
                {"file": "qmd://cold/tainted_lbl.md?index=cold", "score": 0.8},
                {"file": "qmd://cold/unrelated.md?index=cold", "score": 0.7},
            ])
        return "[]"

    md_prop = compile_pack(
        PackRequest(project="P", role="research", task="t", max_admissibility="proprietary"),
        config=cfg, recall_runner=runner_taint,
    )
    assert "unrelated.md" in md_prop
    assert f"`{sha_unrelated}`" in md_prop
    assert "tainted_yaml.md" not in md_prop
    assert "tainted_lbl.md" not in md_prop
    assert "2 cold hit(s) excluded by admissibility or hydration policy" in md_prop

    # 3. hot_root=None: live cold hits MUST be excluded unconditionally (REQ-PCK-02C #1)
    cfg_no_hot = EngineConfig(
        hot_root=None,
        qmd=QmdConfig(collection_roots={"cold": str(cold_root)}),
    )
    md_no_hot = compile_pack(
        PackRequest(project="P", role="research", task="t", max_admissibility="proprietary"),
        config=cfg_no_hot, recall_runner=runner_taint,
    )
    assert "unrelated.md" not in md_no_hot
    assert "3 cold hit(s) excluded by admissibility or hydration policy" in md_no_hot


def test_compile_pack_live_excludes_all_unclassified_hits_even_at_proprietary(tmp_path):
    # REQ-PCK-02B: unmapped, out-of-root, deleted, broken-YAML, empty label, unknown label
    hot_root = tmp_path / "_hot"
    (hot_root / "reference").mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("---\nadmissibility: public\n---\nOutside.\n", encoding="utf-8")

    (hot_root / "reference" / "valid_prop.md").write_text(
        "---\nid: KB-OK\nadmissibility: proprietary\n---\n\n# OK\n", encoding="utf-8")
    (hot_root / "reference" / "broken.md").write_text(
        "---\nid: [bad\nadmissibility: public\n---\n\n# Broken\n", encoding="utf-8")
    (hot_root / "reference" / "empty_lbl.md").write_text(
        '---\nid: KB-E\nadmissibility: ""\n---\n\n# Empty\n', encoding="utf-8")
    (hot_root / "reference" / "secret_lbl.md").write_text(
        "---\nid: KB-S\nadmissibility: secret\n---\n\n# Secret\n", encoding="utf-8")

    payload = json.dumps([
        {"file": "qmd://hot/reference/valid_prop.md", "score": 0.99},
        {"file": "qmd://unmapped/x.md", "score": 0.95},
        {"file": "qmd://hot/../../outside.md", "score": 0.90},
        {"file": "qmd://hot/reference/deleted.md", "score": 0.85},
        {"file": "qmd://hot/reference/broken.md", "score": 0.80},
        {"file": "qmd://hot/reference/empty_lbl.md", "score": 0.75},
        {"file": "qmd://hot/reference/secret_lbl.md", "score": 0.70},
    ])
    cfg = EngineConfig(
        hot_root=str(hot_root),
        qmd=QmdConfig(collection_roots={"hot": str(hot_root)}),
    )
    md = compile_pack(
        PackRequest(project="P", role="execution", task="t",
                    max_hot=10, max_admissibility="proprietary"),
        config=cfg,
        recall_runner=lambda args: payload,
    )
    assert "qmd://hot/reference/valid_prop.md" in md
    assert "6 hot hit(s) excluded by admissibility or hydration policy" in md
    for leak in ("unmapped", "outside.md", "deleted.md", "broken.md",
                 "empty_lbl.md", "secret_lbl.md", "secret"):
        assert leak not in md


def test_resolve_locator_rejects_nul_backslash_urlencoded_and_absolute_paths(tmp_path):
    # Regression for M3 & REQ-PCK-01B / REQ-PCK-02B adversarial locators
    from context_engine.packs.compiler import resolve_locator

    hot_root = tmp_path / "_hot"
    hot_root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("---\nadmissibility: public\n---\nOut.\n", encoding="utf-8")
    (hot_root / "ok.md").write_text("---\nadmissibility: public\n---\nOK.\n", encoding="utf-8")
    roots = {"hot": str(hot_root)}

    bad_locators = [
        "qmd://hot/ok.md\x00evil",
        r"qmd://hot\..\outside.md",
        "qmd://hot/%2e%2e/outside.md",
        "/etc/passwd",
        str(outside),
        "C:/Windows/win.ini",
    ]
    for loc in bad_locators:
        assert resolve_locator(loc, roots) is None

    # End-to-end compile_pack with adversarial locators never crashes and excludes all
    payload = json.dumps([
        {"file": loc, "score": 0.9 - i * 0.01} for i, loc in enumerate(bad_locators)
    ])
    cfg = EngineConfig(hot_root=str(hot_root), qmd=QmdConfig(collection_roots=roots))
    md = compile_pack(
        PackRequest(project="P", role="execution", task="t", max_admissibility="proprietary"),
        config=cfg,
        recall_runner=lambda args: payload,
    )
    assert f"{len(bad_locators)} hot hit(s) excluded by admissibility or hydration policy" in md


def test_compile_pack_unreadable_hot_file_fails_closed_for_cold_hits(tmp_path):
    # Regression for PR #1 Major: unreadable hot artifact must fail closed on cold inheritance
    hot_root = tmp_path / "_hot"
    cold_root = tmp_path / "_cold"
    (hot_root / "reference").mkdir(parents=True)
    cold_root.mkdir(parents=True)

    raw_cold = cold_root / "raw.md"
    raw_cold.write_text("Sensitive raw cold source.\n", encoding="utf-8")
    raw_sha = hashing.sha256_file(str(raw_cold))

    hot_prop = hot_root / "reference" / "restricted.md"
    hot_prop.write_text(
        f"---\nid: KB-R\nadmissibility: proprietary\n"
        f"sources:\n  - sha256: {raw_sha}\n---\n\n# Secret\n",
        encoding="utf-8",
    )

    os.chmod(str(hot_prop), 0o000)
    try:
        # Skip only if running as root where chmod 000 remains readable
        try:
            with open(str(hot_prop), "r", encoding="utf-8"):
                pytest.skip("chmod 000 file remained readable under current privileges")
        except OSError:
            pass

        cfg = EngineConfig(
            hot_root=str(hot_root),
            qmd=QmdConfig(collection_roots={"hot": str(hot_root), "cold": str(cold_root)}),
        )
        cold_payload = json.dumps([{"file": "qmd://cold/raw.md?index=cold", "score": 0.9}])
        md = compile_pack(
            PackRequest(project="P", role="research", task="t", max_admissibility="internal"),
            config=cfg,
            recall_runner=lambda args: cold_payload if "--index" in args else "[]",
        )
        assert "raw.md" not in md
        assert raw_sha not in md
        assert "1 cold hit(s) excluded by admissibility or hydration policy" in md
    finally:
        os.chmod(str(hot_prop), 0o644)

    # Also verify an unreadable subdirectory under hot_root fails closed
    locked_dir = hot_root / "decisions"
    locked_dir.mkdir()
    os.chmod(str(locked_dir), 0o000)
    try:
        try:
            os.listdir(str(locked_dir))
            pytest.skip("chmod 000 dir remained listable under current privileges")
        except OSError:
            pass
        md_dir = compile_pack(
            PackRequest(project="P", role="research", task="t", max_admissibility="internal"),
            config=cfg,
            recall_runner=lambda args: cold_payload if "--index" in args else "[]",
        )
        assert "raw.md" not in md_dir
        assert "1 cold hit(s) excluded by admissibility or hydration policy" in md_dir
    finally:
        os.chmod(str(locked_dir), 0o755)


def test_unknown_role_raises():
    with pytest.raises(ValueError):
        templates.get_role("nonsense")
    with pytest.raises(ValueError):
        compile_pack(PackRequest(project="P", role="nope", task="t"),
                     recall_results={"hot": [], "cold": []})


def test_all_roles_render():
    for role in templates.ROLES:
        md = compile_pack(PackRequest(project="P", role=role, task="t"),
                          recall_results={"hot": [], "cold": [], "weak_hot": False})
        assert f"/ {role}" in md
