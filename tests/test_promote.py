import json
import os

import pytest

from context_engine.core import cadence, promote
from context_engine.core.promote import PromotionError
from context_engine.utils import hashing


def _make_source(tmp_path, text="short content", name="src.md"):
    src = tmp_path / "sources" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(text, encoding="utf-8")
    return str(src), hashing.sha256_file(str(src))


def _stage(tmp_path, *, source_path, source_sha, body=None,
           art_type="reference-note", extra_fm="", gate=None,
           name="artifact.md", crlf=False):
    inbox = tmp_path / "_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    art = inbox / name
    if body is None:
        body = (
            f"---\nid: KB-test\ntype: {art_type}\nstatus: seeded\n"
            f"{extra_fm}"
            f"sources:\n  - sha256: {source_sha}\n    path: {source_path}\n---\n\n"
            "# Test Note\n\n## Section\nshort content\n"
        )
    if crlf:
        art.write_bytes(body.replace("\n", "\r\n").encode("utf-8"))
    else:
        art.write_text(body, encoding="utf-8")
    if gate is not None:
        (inbox / f"{name}.gate.json").write_text(json.dumps(gate), encoding="utf-8")
    return str(art)


def test_promote_success_routes_to_domain_and_cleans_sidecar(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    mp = str(tmp_path / "m.jsonl")
    src_path, src_sha = _make_source(tmp_path, "short content with PROJECTX")
    art = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        body=(
            f"---\nid: KB-test\ntype: reference-note\nstatus: seeded\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Test Note\n\n## Section\nshort content with PROJECTX\n"
        ),
        crlf=True,
    )
    expected_art_sha = hashing.sha256_file(art)
    res = promote.promote(art, str(hot), mp)
    assert res["ok"] is True
    assert res["domain"] == "reference"
    assert res["report"]["artifact_sha256"] == expected_art_sha
    assert os.path.exists(res["dst_abs"])
    assert not os.path.exists(art)
    # REQ-GOV-05: sibling .gate.json removed on promotion
    assert not os.path.exists(art + ".gate.json")
    # Manifest promote row sha256 equals report artifact_sha256
    rows = [json.loads(line) for line in open(mp, encoding="utf-8") if line.strip()]
    assert rows[-1]["op"] == "promote"
    assert rows[-1]["sha256"] == expected_art_sha


def test_promote_rejects_forged_passing_sidecar_direct_call(tmp_path):
    # REQ-GOV-04A: forged passing .gate.json with matching artifact_sha256 MUST FAIL
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(
        tmp_path,
        "## Prompt\nq1\n## Response\nWe spent $500.\n## Prompt\nq2\n## Response\nDone.\n",
    )
    art = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        body=(
            f"---\nid: KB-forged\ntype: decision-record\nstatus: seeded\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Forged\n\n## Section\nWe spent $999.\n\n"
            "## Stripping Ledger\nDropped chatter.\n"
        ),
    )
    art_sha = hashing.sha256_file(art)
    with open(art + ".gate.json", "w", encoding="utf-8") as fh:
        json.dump({
            "artifact_sha256": art_sha,
            "source_sha256s": [src_sha],
            "archetype": "REFERENCE_NOTE",
            "coverage": 1.0,
            "missing": [],
            "unexplained": [],
        }, fh)

    with pytest.raises(PromotionError):
        promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))
    assert os.path.exists(art)


def test_promote_rejects_source_edit_with_digest_mismatch(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(tmp_path, "Budget is $500.")
    art = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        body=(
            f"---\nid: KB-1\ntype: reference-note\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Note\n\n## S\nBudget is $500.\n"
        ),
    )
    # Edit cited source on disk while citation stays unchanged -> digest-mismatch
    with open(src_path, "w", encoding="utf-8") as fh:
        fh.write("Budget is $600.")

    with pytest.raises(PromotionError, match="digest-mismatch"):
        promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))
    # REQ-GOV-04A Check #4: zero scored verdict emitted on digest-mismatch
    assert not os.path.exists(art + ".gate.json")


def test_promote_rejects_ten_plus_one_fabricated_currency_numeric_and_date(tmp_path):
    # REQ-GOV-03A: 10 supported amounts + 1 invented $999 / 42 / 2026-07-01 (score 0.909) MUST FAIL
    hot = tmp_path / "_hot"
    hot.mkdir()
    supported = ", ".join(f"${100 + i}" for i in range(10))
    src_path, src_sha = _make_source(
        tmp_path,
        f"## Prompt\nq1\n## Response\nAmounts: {supported}.\n"
        f"## Prompt\nq2\n## Response\nConfirmed.\n",
    )
    for idx, (extra, pat) in enumerate((
        ("plus $999", r"\$999"),
        ("across 42 teams", r"42"),
        ("starting 2026-07-01", r"2026-07-01"),
        ("at 25% growth", r"25%"),
        ("by 12/31/2024", r"12/31/2024"),
        ("ranging $100-$999", r"\$999"),
        ("capped at $50M", r"\$50M"),
        ("with $100k reserve", r"\$100k"),
        ("targeting $2B market", r"\$2B"),
        ("growing 10-20%", r"20%"),
        ("covering 42-99 items", r"42-99"),
    )):
        art = _stage(
            tmp_path, source_path=src_path, source_sha=src_sha,
            art_type="decision-record", name=f"ten_plus_one_{idx}.md",
            body=(
                f"---\nid: KB-10p1-{idx}\ntype: decision-record\n"
                f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
                f"# Summary\n\n## Findings\nAmounts: {supported}, {extra}.\n\n"
                "## Stripping Ledger\nDropped turns.\n"
            ),
        )
        with pytest.raises(PromotionError, match=pat):
            promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))


def test_promote_rejects_unexplained_near_lossless_substring_collision_and_forged_cadence(
    synth_corpus,
):
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    src = os.path.join(live, "s_unexp.md")
    with open(src, "w", encoding="utf-8") as fh:
        fh.write("Count is 5 and cost is $100.\n")
    sha = hashing.sha256_file(src)
    os.makedirs(cfg.inbox_dir, exist_ok=True)
    art = os.path.join(cfg.inbox_dir, "s_unexp.md")
    with open(art, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-u\ntype: reference-note\n"
            f"sources:\n  - sha256: {sha}\n    path: {src}\n---\n\n"
            "# Note\n\n## S\nCost is $100.\n\n"
            "## Stripping Ledger\nDropped 15 minor figures.\n"
        )
    # Forge a passing sidecar with matching artifact_sha256 for cadence path too
    with open(art + ".gate.json", "w", encoding="utf-8") as fh:
        json.dump({
            "artifact_sha256": hashing.sha256_file(art),
            "source_sha256s": [sha],
            "archetype": "REFERENCE_NOTE",
            "coverage": 1.0,
            "missing": [],
            "unexplained": [],
        }, fh)
    # Low floor isolates unexplained-omission check (5 not matched by 15 in ledger)
    with pytest.raises(PromotionError, match="unexplained"):
        promote.promote(
            art, cfg.hot_root, os.path.join(cfg.manifests_dir, "m1.jsonl"),
            coverage_floors={"REFERENCE_NOTE": 0.40},
        )
    # Cadence gate_and_promote must also reject despite forged sidecar
    res = cadence.gate_and_promote(cfg, os.path.join(cfg.manifests_dir, "m2.jsonl"), {}, True)
    assert res["promoted"] == 0
    assert len(res["failures"]) == 1


def test_promote_aggressive_passes_with_absent_list_markers_and_version(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(
        tmp_path,
        "## Prompt\nq1\n## Response\nPublished release notes on 2026-07-01.\n"
        "## Prompt\nq2\n## Response\nDone.\n",
    )
    art = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        art_type="decision-record",
        body=(
            f"---\nid: KB-rel\ntype: decision-record\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Release\n\n## 1. Release Notes\n"
            "1. Shipped v0.5 on 2026-07-01.\n"
            "2. Tracked as KB-1 and REQ-01.\n\n"
            "## Stripping Ledger\nDropped chatter.\n"
        ),
    )
    res = promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))
    assert res["ok"] is True
    assert res["report"]["faithfulness"] == 1.0

    # REQ-MNT-01: CRLF aggressive artifact with Stripping Ledger also promotes cleanly
    art_crlf = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        art_type="decision-record", name="release_crlf.md", crlf=True,
        body=(
            f"---\nid: KB-rel-crlf\ntype: decision-record\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Release\n\n## 1. Release Notes\n"
            "1. Shipped v0.5 on 2026-07-01.\n\n"
            "## Stripping Ledger\nDropped chatter.\n"
        ),
    )
    res_crlf = promote.promote(art_crlf, str(hot), str(tmp_path / "m.jsonl"))
    assert res_crlf["ok"] is True
    assert not os.path.exists(art_crlf + ".gate.json")


def test_promote_policy_change_and_repaired_artifact(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    mp = str(tmp_path / "m.jsonl")
    src_path, src_sha = _make_source(tmp_path, "Count is 5 and cost is $100.")
    # Initially drops 5 without listing it in ledger -> fails
    art = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        body=(
            f"---\nid: KB-rep\ntype: reference-note\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Note\n\n## S\nCost is $100.\n"
        ),
    )
    with pytest.raises(PromotionError):
        promote.promote(art, str(hot), mp)

    # Repair body to retain both facts -> promotes with coverage= summary
    _stage(
        tmp_path, source_path=src_path, source_sha=src_sha,
        body=(
            f"---\nid: KB-rep\ntype: reference-note\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Note\n\n## S\nCount is 5 and cost is $100.\n"
        ),
    )
    # Policy-only change #1: treat REFERENCE_NOTE as aggressive without ledger -> fails
    with pytest.raises(PromotionError, match="Stripping Ledger"):
        promote.promote(art, str(hot), mp, aggressive_archetypes=["REFERENCE_NOTE"])

    # Policy-only change #2: raising coverage_floors flips passing -> failing on unchanged files
    art_half = _stage(
        tmp_path, source_path=src_path, source_sha=src_sha, name="half.md",
        body=(
            f"---\nid: KB-half\ntype: reference-note\n"
            f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
            "# Note\n\n## S\nCost is $100.\n\n"
            "## Stripping Ledger\nDropped value 5.\n"
        ),
    )
    with pytest.raises(PromotionError, match="below REFERENCE_NOTE floor 0.8"):
        promote.promote(art_half, str(hot), mp, coverage_floors={"REFERENCE_NOTE": 0.80})
    res_half = promote.promote(
        art_half, str(hot), mp, coverage_floors={"REFERENCE_NOTE": 0.50})
    assert res_half["ok"] is True

    # Default policy promotes with coverage=
    res = promote.promote(art, str(hot), mp)
    assert res["ok"] is True
    assert res["gate"].startswith("coverage=")


def test_promote_requires_sources_linkback(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(tmp_path, "body")
    body = "---\nid: KB-x\ntype: reference-note\n---\n\n# T\n\n## S\nbody\n"
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha, body=body)
    with pytest.raises(PromotionError, match="invalid-citation"):
        promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))


def test_promote_requires_confidence_for_configured_type(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(tmp_path, "source-linked claim")
    body = (
        f"---\nid: KB-claim\ntype: distilled-claim\nstatus: reviewed\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
        "# Claim\n\n## Section\nsource-linked claim\n"
    )
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha, body=body)
    with pytest.raises(PromotionError, match="missing confidence"):
        promote.promote(
            art, str(hot), str(tmp_path / "m.jsonl"),
            require_confidence_for_types=["distilled-claim"])


def test_promote_accepts_confidence_for_configured_type(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    mp = str(tmp_path / "m.jsonl")
    src_path, src_sha = _make_source(tmp_path, "source-linked claim")
    body = (
        f"---\nid: KB-claim\ntype: distilled-claim\nstatus: reviewed\n"
        f"confidence: medium\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
        "# Claim\n\n## Section\nsource-linked claim\n"
    )
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha, body=body)
    res = promote.promote(
        art, str(hot), mp, domain_map={"distilled-claim": "claims"},
        require_confidence_for_types=["distilled-claim"])
    assert res["ok"] is True
    assert res["domain"] == "claims"


def test_promote_rejects_invalid_confidence_for_configured_type(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(tmp_path, "source-linked claim")
    body = (
        f"---\nid: KB-claim\ntype: distilled-claim\nstatus: reviewed\n"
        f"confidence: certain\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
        "# Claim\n\n## Section\nsource-linked claim\n"
    )
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha, body=body)
    with pytest.raises(PromotionError, match="not one of"):
        promote.promote(
            art, str(hot), str(tmp_path / "m.jsonl"),
            require_confidence_for_types=["distilled-claim"],
            valid_confidences=["low", "medium", "high"])


def test_promote_refuses_destination_collision(tmp_path):
    hot = tmp_path / "_hot"
    dst_dir = hot / "reference"
    dst_dir.mkdir(parents=True)
    (dst_dir / "artifact.md").write_text("EXISTING", encoding="utf-8")
    src_path, src_sha = _make_source(tmp_path, "short content")
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha)
    with pytest.raises(PromotionError):
        promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))
    assert (dst_dir / "artifact.md").read_text(encoding="utf-8") == "EXISTING"
    assert os.path.exists(art)


def test_promote_rejects_chunk_lint_failure(tmp_path):
    hot = tmp_path / "_hot"
    hot.mkdir()
    src_path, src_sha = _make_source(tmp_path, "x" * 4000)
    big = (
        f"---\nid: KB-x\ntype: reference-note\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
        "# T\n\n## Big\n" + ("x" * 4000) + "\n"
    )
    art = _stage(tmp_path, source_path=src_path, source_sha=src_sha, body=big)
    with pytest.raises(PromotionError, match="chunk_lint"):
        promote.promote(art, str(hot), str(tmp_path / "m.jsonl"))


def test_cadence_same_name_inbox_reuse_evaluates_newcomer_freshly(synth_corpus):
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    src1 = os.path.join(live, "s1.md")
    with open(src1, "w", encoding="utf-8") as fh:
        fh.write("# S1\n\n## Body\nFirst fact $100.\n")
    summary1 = cadence.run(cfg, apply=True, runner=lambda a: "ok")
    assert summary1["promoted"] == 1
    assert not os.path.exists(os.path.join(cfg.inbox_dir, "s1.md.gate.json"))

    # Stage a brand-new artifact under the SAME inbox name s1.md citing a bad source
    src2 = os.path.join(live, "s2.md")
    with open(src2, "w", encoding="utf-8") as fh:
        fh.write("Budget is $500.\n")
    sha2 = hashing.sha256_file(src2)
    reused = os.path.join(cfg.inbox_dir, "s1.md")
    with open(reused, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-reused\ntype: decision-record\n"
            f"sources:\n  - sha256: {sha2}\n    path: {src2}\n---\n\n"
            "# Reused\n\n## Body\nDropped everything.\n"
        )
    res = cadence.gate_and_promote(cfg, os.path.join(cfg.manifests_dir, "m.jsonl"), {}, True)
    assert res["promoted"] == 0
    assert len(res["failures"]) == 1

    # REQ-GOV-04B Check #1: repair s1.md in inbox, delete sidecar, empty hints -> promotes
    # as REFERENCE_NOTE with coverage= summary via cadence.gate_and_promote
    if os.path.exists(reused + ".gate.json"):
        os.remove(reused + ".gate.json")
    os.rename(reused, os.path.join(cfg.inbox_dir, "s2_repaired.md"))
    repaired = os.path.join(cfg.inbox_dir, "s2_repaired.md")
    with open(repaired, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-repaired\ntype: reference-note\n"
            f"sources:\n  - sha256: {sha2}\n    path: {src2}\n---\n\n"
            "# Repaired\n\n## Body\nBudget is $500.\n"
        )
    mp_rep = os.path.join(cfg.manifests_dir, "m_repaired.jsonl")
    res_rep = cadence.gate_and_promote(cfg, mp_rep, {}, True)
    assert res_rep["promoted"] == 1
    assert res_rep["failures"] == []
    assert not os.path.exists(repaired + ".gate.json")
    rows = [json.loads(line) for line in open(mp_rep, encoding="utf-8") if line.strip()]
    assert "coverage=" in rows[-1]["reason"]


def test_promote_blocks_secret_detected_and_leaves_hot_unchanged(tmp_path):
    # REQ-SEC-04A: synthetic secrets assembled dynamically so test source passes CI privacy gate
    hot = tmp_path / "_hot"
    hot.mkdir()
    mp = str(tmp_path / "m.jsonl")

    pem_tok = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvgIBADANBg\n-----END " + "PRIVATE KEY-----"
    aws_tok = "AKIA" + "IOSFODNN7EXAMPLE"
    gh_classic_tok = "gh" + "p_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
    api_tok = "api_key: " + "secretValueForTesting1234567890"

    for idx, secret in enumerate((pem_tok, aws_tok, gh_classic_tok, api_tok)):
        src_path, src_sha = _make_source(
            tmp_path, f"Note containing {secret}", name=f"secret_src_{idx}.md"
        )
        art = _stage(
            tmp_path,
            source_path=src_path,
            source_sha=src_sha,
            name=f"secret_art_{idx}.md",
            body=(
                f"---\nid: KB-sec-{idx}\ntype: reference-note\nstatus: seeded\n"
                f"sources:\n  - sha256: {src_sha}\n    path: {src_path}\n---\n\n"
                f"# Secret\n\n## Section\nNote containing {secret}\n"
            ),
        )
        with pytest.raises(PromotionError, match="secret_detected") as exc_info:
            promote.promote(art, str(hot), mp)
        assert exc_info.value.category == "secret_detected"
        assert os.path.exists(art)
    # Hot Tier remains completely untouched
    assert list(hot.rglob("*")) == []
    assert not os.path.exists(mp)
