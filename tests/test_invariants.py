"""Cross-module invariant tests for REQ-MNT-01A and REQ-MNT-04.

* REQ-MNT-01A: All 9 frontmatter-consuming modules use ``utils.frontmatter``
  with zero duplicate module-local parsers and produce identical LF/CRLF results.
* REQ-MNT-04: Path hints (when sha256 matches), file ``mtime``, LF-vs-CRLF line
  endings, and YAML/mapping key order are non-authoritative for identity,
  deduplication, and gating.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from context_engine.audit import hot_surface
from context_engine.core import (
    chunk_lint,
    delta,
    gatecalc,
    ingest,
    neardup,
    normalize,
    promote,
    provenance,
    seed,
)
from context_engine.models import EngineConfig, PackRequest, QmdConfig
from context_engine.packs import compiler
from context_engine.utils import hashing, manifests
from context_engine.utils.frontmatter import parse_frontmatter

_ALL_NINE_MODULES = (
    gatecalc,
    promote,
    compiler,
    delta,
    seed,
    normalize,
    chunk_lint,
    neardup,
    hot_surface,
)


def test_req_mnt_01a_zero_duplicate_frontmatter_parsers_across_all_nine_modules():
    # Inspection check: every one of the 9 modules delegates to utils.frontmatter
    # and none embeds a legacy LF-only frontmatter parser.
    for mod in _ALL_NINE_MODULES:
        assert mod.__file__ is not None
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert 'startswith("---\\n")' not in src, (
            f"{mod.__name__} still has LF-only startswith parser"
        )
        assert 'find("\\n---\\n"' not in src, (
            f"{mod.__name__} still has LF-only fence search"
        )
        assert "_FRONTMATTER_RE" not in src, (
            f"{mod.__name__} still has duplicate regex frontmatter parser"
        )


def test_req_mnt_01a_lf_crlf_parity_across_all_nine_modules(tmp_path):
    src_file = tmp_path / "src.md"
    src_file.write_text("Budget is $100 and rate is 10%.\n", encoding="utf-8")
    src_sha = hashing.sha256_file(str(src_file))

    lf_doc = (
        f"---\nid: KB-parity\ntype: reference-note\nstatus: active\n"
        f"admissibility: internal\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src_file}\n---\n\n"
        "# Parity Doc\n\n## Overview\nBudget is $100 and rate is 10%.\n"
    )
    crlf_doc = lf_doc.replace("\n", "\r\n")

    # 1. chunk_lint
    assert chunk_lint.lint_text(lf_doc) == chunk_lint.lint_text(crlf_doc) == []

    # 2. neardup
    assert neardup.shingles(lf_doc, k=3) == neardup.shingles(crlf_doc, k=3)

    # 3. seed
    s_lf = seed.build_artifact(
        body=lf_doc, sha256=src_sha, title="T", src_path=str(src_file),
        artifact_type="reference-note", artifact_id="KB-p",
    )
    s_crlf = seed.build_artifact(
        body=crlf_doc, sha256=src_sha, title="T", src_path=str(src_file),
        artifact_type="reference-note", artifact_id="KB-p",
    )
    assert s_lf == s_crlf

    # 4. normalize
    assert (
        normalize.normalize_file(lf_doc, "parity", None, None)
        == normalize.normalize_file(crlf_doc, "parity", None, None)
    )

    # 5. audit_hot / audit_text
    assert hot_surface.audit_text(lf_doc) == hot_surface.audit_text(crlf_doc) == []

    # 6. delta.hot_source_shas
    hot_lf = tmp_path / "hot_lf"
    hot_crlf = tmp_path / "hot_crlf"
    hot_lf.mkdir()
    hot_crlf.mkdir()
    (hot_lf / "a.md").write_bytes(lf_doc.encode("utf-8"))
    (hot_crlf / "a.md").write_bytes(crlf_doc.encode("utf-8"))
    assert delta.hot_source_shas(str(hot_lf)) == delta.hot_source_shas(str(hot_crlf)) == {src_sha}

    # 7. gatecalc
    g_lf = gatecalc.evaluate(str(hot_lf / "a.md"))
    g_crlf = gatecalc.evaluate(str(hot_crlf / "a.md"))
    assert g_lf["coverage"] == g_crlf["coverage"] == 1.0
    assert g_lf["archetype"] == g_crlf["archetype"]
    assert g_lf["source_sha256s"] == g_crlf["source_sha256s"] == [src_sha]

    # 8. promote
    in_lf = tmp_path / "in_lf.md"
    in_crlf = tmp_path / "in_crlf.md"
    in_lf.write_bytes(lf_doc.encode("utf-8"))
    in_crlf.write_bytes(crlf_doc.encode("utf-8"))
    p_lf = promote.promote(str(in_lf), str(tmp_path / "p_hot_lf"), str(tmp_path / "m_lf.jsonl"))
    p_crlf = promote.promote(
        str(in_crlf), str(tmp_path / "p_hot_crlf"), str(tmp_path / "m_crlf.jsonl")
    )
    assert p_lf["domain"] == p_crlf["domain"] == "reference"
    assert p_lf["archetype"] == p_crlf["archetype"]

    # 9. packs/compiler live hydration
    cfg_lf = EngineConfig(
        hot_root=str(hot_lf), qmd=QmdConfig(collection_roots={"hot": str(hot_lf)})
    )
    cfg_crlf = EngineConfig(
        hot_root=str(hot_crlf), qmd=QmdConfig(collection_roots={"hot": str(hot_crlf)})
    )
    hit_payload = json.dumps([{"file": "qmd://hot/a.md", "score": 0.9}])
    d_lf = compiler.compile_pack_data(
        PackRequest(project="P", role="execution", task="t", max_admissibility="internal"),
        config=cfg_lf, recall_runner=lambda _a: hit_payload,
    )
    d_crlf = compiler.compile_pack_data(
        PackRequest(project="P", role="execution", task="t", max_admissibility="internal"),
        config=cfg_crlf, recall_runner=lambda _a: hit_payload,
    )
    assert len(d_lf["hot"]) == len(d_crlf["hot"]) == 1
    assert d_lf["hot"][0]["admissibility"] == d_crlf["hot"][0]["admissibility"] == "internal"


def test_req_mnt_04_path_hints_mtime_line_endings_and_key_order_are_non_authoritative(
    tmp_path,
):
    # 1. Path hints: stale inline sources[].path still verifies when sha256 resolves via DB
    live = tmp_path / "live"
    live.mkdir()
    src = live / "real_location.md"
    src.write_text("Price is $250.\n", encoding="utf-8")
    src_sha = hashing.sha256_file(str(src))

    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(
        mp, op="seed", src_abs=str(src), dst_abs=str(src),
        sha256=src_sha, size_bytes=src.stat().st_size, reason="test", stage="test",
    )
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)

    art_real_hint = tmp_path / "art_real_hint.md"
    art_stale_hint = tmp_path / "art_stale_hint.md"
    art_real_hint.write_text(
        f"---\nid: KB-1\ntype: reference-note\n"
        f"sources:\n  - sha256: {src_sha}\n    path: {src}\n---\n\n"
        "# T\n\n## S\nPrice is $250.\n",
        encoding="utf-8",
    )
    art_stale_hint.write_text(
        f"---\nid: KB-1\ntype: reference-note\n"
        f"sources:\n  - sha256: {src_sha}\n    path: /nonexistent/old/renamed.md\n---\n\n"
        "# T\n\n## S\nPrice is $250.\n",
        encoding="utf-8",
    )
    r_real = gatecalc.evaluate(str(art_real_hint), db)
    r_stale = gatecalc.evaluate(str(art_stale_hint), db)
    assert r_real["coverage"] == r_stale["coverage"] == 1.0
    assert r_real["source_sha256s"] == r_stale["source_sha256s"] == [src_sha]

    # 2. mtime: changing file mtime leaves delta seen-set & FeedEvidence idempotency unchanged
    hot = tmp_path / "_hot"
    hot.mkdir()
    delta_before = delta.new_files([str(live)], str(tmp_path / "absent.sqlite"), str(hot))
    os.utime(src, (1_700_000_000, 1_700_000_000))
    delta_after = delta.new_files([str(live)], str(tmp_path / "absent.sqlite"), str(hot))
    assert delta_before == delta_after

    prov = ingest.IngestProvenance(
        cold_root=str(tmp_path / "_cold"),
        manifest_path=str(tmp_path / "_prov_ingest" / "m.jsonl"),
    )
    rec_a = {
        "kind": "DECISION",
        "work_unit_id": "wu-1",
        "source_ref": "substrate://ref/1",
        "summary": "Adopted invariant.",
        "sha256": src_sha,
    }
    first = ingest.ingest([rec_a], provenance=prov)[0]
    os.utime(first.cold_path, (1_600_000_000, 1_600_000_000))
    second = ingest.ingest([rec_a], provenance=prov)[0]
    assert second.duplicate is True
    assert second.evidence_sha256 == first.evidence_sha256

    # 3. LF vs CRLF: frontmatter + heading parsing identical
    lf = "---\nid: KB-1\ntype: reference-note\n---\n\n# Heading\n\n## Sub\nText.\n"
    crlf = lf.replace("\n", "\r\n")
    assert parse_frontmatter(lf).data == parse_frontmatter(crlf).data
    assert parse_frontmatter(lf).body == parse_frontmatter(crlf).body
    assert chunk_lint.lint_text(lf) == chunk_lint.lint_text(crlf) == []

    # 4. YAML & mapping key order: permuted key order produces identical parse & idempotency
    fm_order_1 = "---\nid: KB-1\nstatus: seeded\ntype: reference-note\n---\n\n# T\n\n## S\nOk.\n"
    fm_order_2 = "---\ntype: reference-note\nid: KB-1\nstatus: seeded\n---\n\n# T\n\n## S\nOk.\n"
    assert parse_frontmatter(fm_order_1).data == parse_frontmatter(fm_order_2).data

    rec_reordered = {
        "sha256": src_sha,
        "summary": "Adopted invariant.",
        "source_ref": "substrate://ref/1",
        "work_unit_id": "wu-1",
        "kind": "DECISION",
    }
    third = ingest.ingest([rec_reordered], provenance=prov)[0]
    assert third.duplicate is True
    assert third.evidence_sha256 == first.evidence_sha256
