import json
import os

import pytest

from context_engine.core import gatecalc, provenance
from context_engine.core.gatecalc import GateError
from context_engine.utils import hashing


def _empty_index(tmp_path):
    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir(exist_ok=True)
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)
    return db


def _artifact(tmp_path, sources, body, *, name="artifact.md", crlf=False):
    art = tmp_path / "_inbox" / name
    art.parent.mkdir(parents=True, exist_ok=True)
    src_lines = []
    for s in sources:
        src_lines.append(f"  - sha256: {s['sha256']}")
        if "path" in s:
            src_lines.append(f"    path: {s['path']}")
    text = (
        "---\nid: KB-x\ntype: reference-note\nsources:\n"
        + "\n".join(src_lines)
        + f"\n---\n\n{body}\n"
    )
    if crlf:
        art.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    else:
        art.write_text(text, encoding="utf-8")
    return str(art)


def test_evaluate_near_lossless_records_digests_archetype_and_unexplained(tmp_path):
    db = _empty_index(tmp_path)
    source = tmp_path / "live" / "src.md"
    source.parent.mkdir()
    source.write_text("Count is 5 and cost is $100.", encoding="utf-8")
    sha = hashing.sha256_file(str(source))
    # Lowercase 64-hex input must be accepted and stored uppercase
    art = _artifact(
        tmp_path,
        [{"sha256": sha.lower(), "path": str(source)}],
        "# Note\n\n## S\nCost is $100.\n\n## Stripping Ledger\nDropped value 5.",
        crlf=True,
    )
    report = gatecalc.evaluate(art, db)
    assert report["archetype"] == "REFERENCE_NOTE"
    assert report["artifact_sha256"] == hashing.sha256_file(art)
    assert report["source_sha256s"] == [sha]
    assert report["coverage"] == 0.5
    assert report["missing"] == ["5"]
    assert report["unexplained"] == []


def test_evaluate_aggressive_faithfulness_derived_from_chat_source(tmp_path):
    db = _empty_index(tmp_path)
    source = tmp_path / "live" / "chat.md"
    source.parent.mkdir()
    source.write_text(
        "## Prompt\nq1\n## Response\nWe spent $500.\n## Prompt\nq2\n## Response\nDone.\n",
        encoding="utf-8",
    )
    sha = hashing.sha256_file(str(source))
    art = _artifact(
        tmp_path,
        [{"sha256": sha, "path": str(source)}],
        "# Chat Summary\n\n## Findings\nWe spent $500.\n\n## Stripping Ledger\nDropped chatter.",
    )
    report = gatecalc.evaluate(art, db)
    assert report["archetype"] == "EXPLORATORY_CHAT"
    assert report["faithfulness"] == 1.0
    assert report["unsupported"] == []
    assert report["unsupported_critical"] == []


def test_evaluate_three_way_source_error_taxonomy(tmp_path):
    db = _empty_index(tmp_path)
    # 1. invalid-citation: short digest AB / AABBCC
    art_short = _artifact(
        tmp_path, [{"sha256": "AABBCC", "path": "/no/file.md"}],
        "# x\n\n## s\nbody", name="short.md")
    with pytest.raises(GateError) as e_short:
        gatecalc.evaluate(art_short, db)
    assert e_short.value.category == "invalid-citation"

    # 2. unverifiable-source: valid 64-hex digest, no readable file
    valid_missing = "F" * 64
    art_missing = _artifact(
        tmp_path, [{"sha256": valid_missing, "path": str(tmp_path / "missing.md")}],
        "# x\n\n## s\nbody", name="missing.md")
    with pytest.raises(GateError) as e_miss:
        gatecalc.evaluate(art_missing, db)
    assert e_miss.value.category == "unverifiable-source"

    # 3. digest-mismatch: decoy file at inline path
    decoy = tmp_path / "decoy.md"
    decoy.write_text("Invented claim $999.", encoding="utf-8")
    real_sha = "E" * 64
    art_decoy = _artifact(
        tmp_path, [{"sha256": real_sha, "path": str(decoy)}],
        "# x\n\n## s\nInvented claim $999.", name="decoy.md")
    with pytest.raises(GateError) as e_decoy:
        gatecalc.evaluate(art_decoy, db)
    assert e_decoy.value.category == "digest-mismatch"


def test_evaluate_multisource_partial_failure_and_conservative_tiebreaker(tmp_path):
    db = _empty_index(tmp_path)
    ref = tmp_path / "live" / "ref.md"
    ref.parent.mkdir()
    ref.write_text("Budget is $100.", encoding="utf-8")
    chat = tmp_path / "live" / "chat.md"
    chat.write_text(
        "## Prompt\nq1\n## Response\nCount is 5.\n## Prompt\nq2\n## Response\nOk.\n",
        encoding="utf-8",
    )
    ref_sha = hashing.sha256_file(str(ref))
    chat_sha = hashing.sha256_file(str(chat))

    # Partial failure: 1 good + 1 short digest -> rejected
    art_partial = _artifact(
        tmp_path,
        [{"sha256": ref_sha, "path": str(ref)}, {"sha256": "AB", "path": str(chat)}],
        "# x\n\n## s\nBudget is $100.", name="partial.md",
    )
    with pytest.raises(GateError) as e_partial:
        gatecalc.evaluate(art_partial, db)
    assert e_partial.value.category == "invalid-citation"

    # Both verified: REFERENCE_NOTE + EXPLORATORY_CHAT -> conservative REFERENCE_NOTE coverage
    art_both = _artifact(
        tmp_path,
        [{"sha256": chat_sha, "path": str(chat)}, {"sha256": ref_sha, "path": str(ref)}],
        "# Combined\n\n## S\nBudget is $100 and count is 5.\n",
        name="both.md",
    )
    report = gatecalc.evaluate(art_both, db)
    assert report["archetype"] == "REFERENCE_NOTE"
    assert report["source_sha256s"] == [chat_sha, ref_sha]
    assert report["coverage"] == 1.0

    # REQ-GOV-04D: omitting a fact from source 2 drops coverage below 1.0
    art_drop = _artifact(
        tmp_path,
        [{"sha256": chat_sha, "path": str(chat)}, {"sha256": ref_sha, "path": str(ref)}],
        "# Combined\n\n## S\nCount is 5 only.\n",
        name="both_drop.md",
    )
    report_drop = gatecalc.evaluate(art_drop, db)
    assert report_drop["coverage"] < 1.0
    assert "$100" in report_drop["missing"]

    # Partial failure with decoy on second source -> digest-mismatch
    decoy = tmp_path / "live" / "decoy.md"
    decoy.write_text("tampered content", encoding="utf-8")
    art_partial_decoy = _artifact(
        tmp_path,
        [{"sha256": ref_sha, "path": str(ref)}, {"sha256": chat_sha, "path": str(decoy)}],
        "# x\n\n## s\nBudget is $100.",
        name="partial_decoy.md",
    )
    with pytest.raises(GateError) as e_pdecoy:
        gatecalc.evaluate(art_partial_decoy, db)
    assert e_pdecoy.value.category == "digest-mismatch"

    # REQ-GOV-04B: DECISION_LOG (0.40) + FINISHED_REPORT (0.80) -> strictest floor (FINISHED_REPORT)
    dlog = tmp_path / "live" / "dlog.md"
    dlog.write_text("## Decision 1\nAdopted $10.\n", encoding="utf-8")
    frep = tmp_path / "live" / "frep.md"
    frep.write_text("## Table of Contents\nOverview $20.\n", encoding="utf-8")
    dlog_sha = hashing.sha256_file(str(dlog))
    frep_sha = hashing.sha256_file(str(frep))
    art_dl_fr = _artifact(
        tmp_path,
        [{"sha256": dlog_sha, "path": str(dlog)}, {"sha256": frep_sha, "path": str(frep)}],
        "# Combined\n\n## S\nAdopted $10. Overview $20.\n",
        name="dl_fr.md",
    )
    r_dl_fr = gatecalc.evaluate(art_dl_fr, db)
    assert r_dl_fr["archetype"] == "FINISHED_REPORT"


def test_evaluate_resolves_verified_source_via_provenance_index_without_inline_path(tmp_path):
    from context_engine.utils import manifests

    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir()
    src = tmp_path / "cold" / "orig.md"
    src.parent.mkdir()
    src.write_text("Budget is $250.", encoding="utf-8")
    sha = hashing.sha256_file(str(src))
    manifests.append(
        str(manifests_dir / "m.jsonl"),
        op="move",
        src_abs=str(tmp_path / "gone" / "orig.md"),
        dst_abs=str(src),
        sha256=sha,
        size_bytes=src.stat().st_size,
        reason="moved cold",
        stage="layer0",
    )
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)
    art = _artifact(
        tmp_path,
        [{"sha256": sha}],
        "# Note\n\n## S\nBudget is $250.",
        name="indexed.md",
    )
    report = gatecalc.evaluate(art, db)
    assert report["source_sha256s"] == [sha]
    assert report["coverage"] == 1.0


def test_write_gate_always_recomputes_fresh(tmp_path):
    db = _empty_index(tmp_path)
    source = tmp_path / "live" / "src.md"
    source.parent.mkdir()
    source.write_text("content with PROJECTX", encoding="utf-8")
    sha = hashing.sha256_file(str(source))
    art = _artifact(
        tmp_path, [{"sha256": sha, "path": str(source)}], "# n\n\n## s\nno match")
    first = gatecalc.write_gate(art, None, db)
    assert first["coverage"] < 1.0
    # Edit artifact to fix coverage -> second write_gate recomputes fresh!
    _artifact(
        tmp_path, [{"sha256": sha, "path": str(source)}], "# n\n\n## s\ncontent with PROJECTX")
    second = gatecalc.write_gate(art, None, db)
    assert second["coverage"] == 1.0
    with open(art + ".gate.json", encoding="utf-8") as fh:
        assert json.load(fh)["coverage"] == 1.0
    assert os.path.exists(art + ".gate.json")
