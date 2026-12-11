"""Tests for Slice 3 built-in local SQLite recall adapter (REQ-RET-01..05,
REQ-PRF-02, REQ-REL-02, REQ-REL-05, REQ-MNT-02)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from context_engine import config
from context_engine.adapters.base import get_recall_adapter
from context_engine.adapters.local_sqlite import LocalSqliteAdapter
from context_engine.cli import main
from context_engine.core import cadence, ingest, provenance
from context_engine.models import EngineConfig, PackRequest, ProjectConfig, RecallConfig
from context_engine.packs.compiler import compile_pack, compile_pack_data
from context_engine.utils import hashing, manifests


def _make_local_cfg(tmp_path: Path, **recall_overrides: object) -> EngineConfig:
    org = tmp_path / "_org"
    live = org / "live"
    hot = org / "_hot"
    inbox = hot / "_inbox"
    held = org / "_held"
    prov = org / "_provenance"
    for d in (live, hot, inbox, held, prov):
        d.mkdir(parents=True, exist_ok=True)
    recall_data: dict[str, object] = {
        "backend": "local_sqlite",
        "db_path": str(prov / "recall.sqlite"),
        "busy_timeout_ms": 5000,
        **recall_overrides,
    }
    return EngineConfig(
        org_root=str(org),
        live_roots=[str(live)],
        hot_root=str(hot),
        inbox_dir=str(inbox),
        queue_dir=str(inbox / "_queue"),
        held_root=str(held),
        superseded_root=str(held / "superseded-originals"),
        near_dup_cold=str(held / "near-dup"),
        manifests_dir=str(prov),
        index_db=str(prov / "INDEX.sqlite"),
        recall=RecallConfig.from_dict(recall_data),
    )


def test_req_ret_01_standalone_local_sqlite_pack_with_zero_external_cli(
    tmp_path, monkeypatch, capsys
):
    # REQ-RET-01: with no qmd on PATH, local_sqlite indexes and powers context-engine pack
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root and cfg.held_root

    hot_dec = Path(cfg.hot_root) / "decisions"
    hot_dec.mkdir(parents=True)
    hot_ok = hot_dec / "cache-policy.md"
    hot_ok.write_text(
        "---\nid: KB-cache\nstatus: stable\ntype: decision-record\n"
        "admissibility: internal\nsources:\n  - sha256: " + ("A" * 64) + "\n---\n\n"
        "# Cache Policy\n\n## Invalidation Rules\n"
        "Use epoch tokens for deterministic cache invalidation across nodes.\n",
        encoding="utf-8",
    )
    hot_prop = hot_dec / "secret-cache.md"
    hot_prop.write_text(
        "---\nid: KB-secret-cache\nstatus: stable\ntype: decision-record\n"
        "admissibility: proprietary\nsources:\n  - sha256: " + ("B" * 64) + "\n---\n\n"
        "# Secret Cache\n\n## Restricted Details\n"
        "Deterministic cache invalidation proprietary internals.\n",
        encoding="utf-8",
    )
    cold_note = Path(cfg.held_root) / "raw-cache-transcript.md"
    cold_note.write_text(
        "# Raw Cache Discussion\n\nOriginal notes on deterministic cache invalidation.\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "context-engine.yml"
    cfg_path.write_text(config.dump_config(cfg), encoding="utf-8")

    # Strip PATH so zero external CLI binaries (including qmd) can be found
    monkeypatch.setenv("PATH", "")

    assert main(["reindex", "--apply", "--config", str(cfg_path), "--json"]) == 0
    rx_out = json.loads(capsys.readouterr().out)
    assert rx_out["ok"] is True
    assert rx_out["hot_docs"] == 2
    assert rx_out["cold_docs"] == 1

    assert main(["doctor", "--config", str(cfg_path), "--json"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["recall_backend"] == "local_sqlite"
    assert doc_out["recall_available"] is True

    assert main([
        "pack", "--project", "Demo", "--role", "research",
        "--task", "deterministic cache invalidation",
        "--max-admissibility", "internal",
        "--config", str(cfg_path), "--json",
    ]) == 0
    pack = json.loads(capsys.readouterr().out)
    assert len(pack["hot"]) == 1
    assert pack["hot"][0]["sha256"] == hashing.sha256_file(str(hot_ok))
    assert len(pack["cold"]) == 1
    assert pack["cold"][0]["sha256"] == hashing.sha256_file(str(cold_note))
    # Proprietary hot hit excluded and redacted under REQ-PCK-03 / REQ-IF-03B
    assert pack["excluded_counts"] == {"hot": 1, "cold": 0}
    assert "secret-cache" not in json.dumps(pack)


def test_req_ret_02_section_granularity_frontmatter_aliases_and_typed_links(tmp_path):
    # REQ-RET-02: H2/H3 section granularity + frontmatter aliases + typed links
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    (ref / "protocol.md").write_text(
        "---\n"
        "id: KB-proto-2\n"
        "status: stable\n"
        "type: reference-note\n"
        "aliases:\n"
        "  - quantum toaster protocol\n"
        "  - QTP-9\n"
        "links:\n"
        "  related:\n"
        "    - KB-proto-1\n"
        "  supersedes:\n"
        "    - KB-proto-0\n"
        "  derived_from:\n"
        "    - KB-origin\n"
        "sources:\n"
        f"  - sha256: {'C' * 64}\n"
        "---\n\n"
        "# Synchronization Spec\n\n"
        "## Handshake Sequence\n"
        "Establish lease before replicating state.\n"
        "```python\n"
        "## Not a section heading inside code fence\n"
        "```\n\n"
        "### Timeout Recovery\n"
        "Back off exponentially on transient disconnect.\n",
        encoding="utf-8",
    )

    adapter = LocalSqliteAdapter(cfg)
    res = adapter.reindex(apply=True)
    assert res["hot_docs"] == 1
    # Exactly 2 H2/H3 sections (fenced ## ignored)
    assert res["hot_sections"] == 2

    # Query strictly by frontmatter alias phrase absent from body text
    rec = adapter.recall("quantum toaster protocol", include_cold=False)
    assert rec["ok"] is True
    assert len(rec["hot"]) >= 1
    top = rec["hot"][0]
    assert top["artifact_id"] == "KB-proto-2"
    assert "quantum toaster protocol" in top["aliases"]
    assert {"type": "related", "target": "KB-proto-1"} in top["links"]
    assert {"type": "supersedes", "target": "KB-proto-0"} in top["links"]
    assert {"type": "derived_from", "target": "KB-origin"} in top["links"]

    # Section-specific query targets the exact H3 section
    sec_rec = adapter.recall("exponentially transient disconnect", include_cold=False)
    assert sec_rec["hot"][0]["heading"] == "Timeout Recovery"


def test_req_ret_03_cold_markdown_and_feed_evidence_json_indexed(tmp_path):
    # REQ-RET-03: index cold Markdown + context-engine/feed-evidence@1 JSON records
    cfg = _make_local_cfg(tmp_path)
    assert cfg.held_root and cfg.manifests_dir

    cold_md = Path(cfg.held_root) / "legacy-note.md"
    cold_md.write_text("# Legacy Note\n\nCobalt calibration notes.\n", encoding="utf-8")

    prov = ingest.IngestProvenance(
        cold_root=str(Path(cfg.held_root) / "ingested"),
        manifest_path=str(Path(cfg.manifests_dir) / "ingest.jsonl"),
        received_from="test",
    )
    receipt = ingest.ingest(
        [
            {
                "kind": "ACCEPTANCE",
                "work_unit_id": "wu-2026-slice3",
                "source_ref": "substrate://ledger/wu-2026-slice3",
                "summary": "Verified zymurgy flux threshold passed.",
                "sha256": hashing.sha256_text("substrate-bytes"),
            }
        ],
        provenance=prov,
    )[0]

    adapter = LocalSqliteAdapter(cfg)
    stats = adapter.reindex(apply=True)
    assert stats["cold_docs"] == 2

    rec = adapter.recall("zymurgy flux threshold", include_cold=True)
    assert rec["ok"] is True
    assert len(rec["cold"]) == 1
    hit = rec["cold"][0]
    assert hit["sha256"] == receipt.evidence_sha256
    assert hit["advisory"] is True
    assert hit["is_truth_source"] is False
    assert hit["schema"] == "context-engine/feed-evidence@1"
    assert hit["work_unit_id"] == "wu-2026-slice3"

    rec_md = adapter.recall("cobalt calibration", include_cold=True)
    assert len(rec_md["cold"]) == 1
    assert rec_md["cold"][0]["sha256"] == hashing.sha256_file(str(cold_md))

    # End-to-end compile_pack_data hydrates feed-evidence@1 cold hit preserving advisory=True
    pack_data = compile_pack_data(
        PackRequest(project="Demo", role="research", task="zymurgy flux threshold"),
        config=cfg,
    )
    assert len(pack_data["cold"]) == 1
    assert pack_data["cold"][0]["sha256"] == receipt.evidence_sha256
    assert pack_data["cold"][0]["advisory"] is True


def test_req_ret_04_hybrid_semantic_and_lexical_rrf_fusion(tmp_path):
    # REQ-RET-04: union of semantic cosine + lexical FTS5 returns both pure-lexical
    # and pure-semantic matches in top 3.
    cfg = _make_local_cfg(tmp_path, semantic_enabled=True)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)

    docs = {
        "lex_only.md": ("## Exact Token Match", "Contains unique token xylophone42."),
        "sem_only.md": ("## Conceptual Match", "Zero keyword overlap with query words."),
        "both_match.md": ("## Dual Match", "Contains xylophone42 and semantic concept."),
        "filler_a.md": ("## Filler A", "Unrelated gardening discussion about mulch."),
        "filler_b.md": ("## Filler B", "Unrelated sailing discussion about knots."),
    }
    for fname, (hdr, body) in docs.items():
        (ref / fname).write_text(
            f"---\nid: KB-{fname[:-3]}\nstatus: stable\ntype: reference-note\n"
            f"sources:\n  - sha256: {'D' * 64}\n---\n\n# {fname}\n\n{hdr}\n{body}\n",
            encoding="utf-8",
        )

    # Deterministic synthetic embedder:
    # - query "xylophone42" -> zero vector (strictly lexical-only match, cosine == 0 for all docs)
    # - query "abstract meaning" -> [1, 0, 0, 0] (strictly semantic-only match, 0 word overlap)
    def fake_embedder(texts: list[str]) -> list[list[float]]:
        vecs: list[list[float]] = []
        for t in texts:
            low = t.lower()
            if low.strip() == "xylophone42":
                vecs.append([0.0, 0.0, 0.0, 0.0])
            elif "conceptual match" in low or "abstract meaning" in low:
                vecs.append([1.0, 0.0, 0.0, 0.0])
            elif "dual match" in low:
                vecs.append([0.8, 0.0, 0.0, 0.6])
            elif "mulch" in low:
                vecs.append([0.0, 1.0, 0.0, 0.0])
            elif "knots" in low:
                vecs.append([0.0, 0.0, 1.0, 0.0])
            else:
                vecs.append([0.0, 0.0, 0.0, 1.0])
        return vecs

    adapter = LocalSqliteAdapter(cfg, embedder=fake_embedder)
    stats = adapter.reindex(apply=True)
    assert stats["semantic_enabled"] is True

    # Query matching lex_only solely lexically (zero cosine similarity)
    lex_rec = adapter.recall("xylophone42", include_cold=False)
    top3_lex = [h["artifact_id"] for h in lex_rec["hot"][:3]]
    assert "KB-lex_only" in top3_lex
    assert "KB-both_match" in top3_lex

    # Query matching sem_only solely semantically (zero lexical overlap)
    sem_rec = adapter.recall("abstract meaning", include_cold=False)
    top3_sem = [h["artifact_id"] for h in sem_rec["hot"][:3]]
    assert "KB-sem_only" in top3_sem
    assert top3_sem[0] == "KB-sem_only"

def test_req_ret_05_prefer_domains_score_multiplier_retains_cross_domain_hits(tmp_path):
    # REQ-RET-05 / TBR-6: prefer_domains score multiplier (default 1.15) ranks
    # preferred domain first while retaining cross-domain hits.
    assert EngineConfig().prefer_domain_boost == 1.15
    with pytest.raises(ValueError, match="prefer_domain_boost"):
        EngineConfig.from_dict({"prefer_domain_boost": 0.9})

    hits = [
        {"path": "local://hot/reference/doc.md", "score": 0.80, "admissibility": "internal"},
        {"path": "local://hot/decisions/adr.md", "score": 0.80, "admissibility": "internal"},
    ]
    pcfg = ProjectConfig(project="Demo", prefer_domains=["decisions"])
    req = pcfg.to_pack_request(role="execution", task="check policy")
    assert req.prefer_domains == ["decisions"]

    data = compile_pack_data(
        req,
        config=EngineConfig(),
        recall_results={"hot": hits, "cold": [], "weak_hot": False},
    )
    assert len(data["hot"]) == 2
    assert data["hot"][0]["path"] == "local://hot/decisions/adr.md"
    assert data["hot"][0]["score"] == pytest.approx(0.80 * 1.15, rel=1e-5)
    assert data["hot"][1]["path"] == "local://hot/reference/doc.md"
    assert data["hot"][1]["score"] == 0.80

    # Empty prefer_domains keeps original order and byte-identical output
    md_a = compile_pack(
        PackRequest(project="Demo", role="execution", task="t"),
        recall_results={"hot": hits, "cold": [], "weak_hot": False},
    )
    md_b = compile_pack(
        PackRequest(project="Demo", role="execution", task="t", prefer_domains=[]),
        recall_results={"hot": hits, "cold": [], "weak_hot": False},
    )
    assert md_a == md_b

    # Live local_sqlite end-to-end prefer_domains boost over identically scored hot docs
    cfg_live = _make_local_cfg(tmp_path)
    assert cfg_live.hot_root
    for dom in ("reference", "decisions"):
        d = Path(cfg_live.hot_root) / dom
        d.mkdir(parents=True)
        (d / "same.md").write_text(
            f"---\nid: KB-{dom}\nstatus: stable\ntype: reference-note\n"
            f"sources:\n  - sha256: {'9' * 64}\n---\n\n"
            "# Identical Policy\n\n## Rule\nQuorum consensus epoch boundary.\n",
            encoding="utf-8",
        )
    LocalSqliteAdapter(cfg_live).reindex(apply=True)
    live_data = compile_pack_data(
        PackRequest(
            project="Demo",
            role="execution",
            task="quorum consensus epoch boundary",
            prefer_domains=["decisions"],
        ),
        config=cfg_live,
    )
    assert len(live_data["hot"]) == 2
    assert live_data["hot"][0]["domain"] == "decisions"
    assert live_data["hot"][1]["domain"] == "reference"
    assert live_data["hot"][0]["score"] > live_data["hot"][1]["score"]


def test_req_prf_02_1000_artifact_p95_query_latency_under_250ms(tmp_path):
    # REQ-PRF-02 / TBR-1: P95 hot+cold lexical query over 1,000 artifacts <= 250 ms
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root and cfg.held_root
    ref = Path(cfg.hot_root) / "reference"
    dec = Path(cfg.hot_root) / "decisions"
    ref.mkdir(parents=True)
    dec.mkdir(parents=True)
    cold = Path(cfg.held_root)

    topics = [
        "kubernetes scheduling affinity",
        "postgres vacuum freeze horizon",
        "oauth token rotation policy",
        "telemetry span sampling budget",
        "circuit breaker retry backoff",
    ]
    for i in range(800):
        folder = dec if i % 2 == 0 else ref
        topic = topics[i % len(topics)]
        (folder / f"art_{i:04d}.md").write_text(
            f"---\nid: KB-{i:04d}\nstatus: stable\ntype: reference-note\n"
            f"aliases:\n  - alias_{i:04d}\n"
            f"sources:\n  - sha256: {'E' * 64}\n---\n\n"
            f"# Artifact {i}\n\n## Overview\nNotes on {topic} batch {i}.\n\n"
            f"## Details\nOperational invariant item_{i:04d} for {topic}.\n",
            encoding="utf-8",
        )
    for j in range(200):
        topic = topics[j % len(topics)]
        (cold / f"cold_{j:04d}.md").write_text(
            f"# Cold Original {j}\n\nRaw transcript covering {topic} marker_{j:04d}.\n",
            encoding="utf-8",
        )

    adapter = LocalSqliteAdapter(cfg)
    stats = adapter.reindex(apply=True)
    assert stats["hot_docs"] == 800
    assert stats["cold_docs"] == 200

    latencies_ms: list[float] = []
    queries = [
        "kubernetes scheduling affinity",
        "postgres vacuum freeze",
        "oauth token rotation",
        "telemetry span sampling",
        "circuit breaker backoff",
        "alias_0400",
        "item_0750",
        "marker_0150",
    ]
    for idx in range(25):
        q = queries[idx % len(queries)]
        t0 = time.perf_counter()
        res = adapter.recall(q, include_cold=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["ok"] is True
        latencies_ms.append(elapsed_ms)

    latencies_ms.sort()
    p95_idx = min(int(0.95 * len(latencies_ms)), len(latencies_ms) - 1)
    p95_ms = latencies_ms[p95_idx]
    assert p95_ms <= 250.0, f"P95 latency {p95_ms:.2f} ms exceeded 250 ms ceiling"


def test_req_rel_02_concurrent_readers_during_reindex_and_readonly_pack_zero_writes(tmp_path):
    # REQ-REL-02 / TBR-3 & REQ-IF-01: concurrent readers survive reindex with 0 errors,
    # and read-only pack creates 0 new files in the index directory.
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root and cfg.held_root and cfg.manifests_dir
    assert cfg.recall.busy_timeout_ms >= 5000

    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    for i in range(25):
        (ref / f"doc_{i}.md").write_text(
            f"---\nid: KB-{i}\nstatus: stable\ntype: reference-note\n"
            f"sources:\n  - sha256: {'F' * 64}\n---\n\n"
            f"# Doc {i}\n\n## Section\nConcurrency invariant check alpha_{i}.\n",
            encoding="utf-8",
        )
    adapter = LocalSqliteAdapter(cfg)
    adapter.reindex(apply=True)

    stop = threading.Event()
    errors: list[BaseException] = []
    read_count = 0
    count_lock = threading.Lock()

    def _reader() -> None:
        nonlocal read_count
        local_adapter = LocalSqliteAdapter(cfg)
        while not stop.is_set():
            try:
                res = local_adapter.recall("concurrency invariant alpha_5", include_cold=True)
                if not res["ok"]:
                    errors.append(RuntimeError(f"recall failed: {res['error']}"))
                    return
                with count_lock:
                    read_count += 1
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                return

    threads = [threading.Thread(target=_reader) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for _ in range(5):
            rx = adapter.reindex(apply=True)
            assert rx["ok"] is True
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)

    assert errors == []
    assert read_count > 0

    # Read-only pack creates zero new files in index directory (no -wal/-shm/-journal)
    idx_dir = Path(cfg.manifests_dir)
    before_files = sorted(os.listdir(idx_dir))
    if sys.platform != "win32":
        idx_dir.chmod(0o555)
    try:
        data = compile_pack_data(
            PackRequest(project="Demo", role="research", task="concurrency invariant"),
            config=cfg,
        )
        assert len(data["hot"]) >= 1
    finally:
        if sys.platform != "win32":
            idx_dir.chmod(0o755)
    assert sorted(os.listdir(idx_dir)) == before_files


def test_req_rel_05_rebuild_both_indexes_after_deletion_restores_identical_results(tmp_path):
    # REQ-REL-05: deleting index_db + recall.sqlite and running detect + reindex
    # restores identical provenance resolution and recall results.
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root and cfg.held_root and cfg.manifests_dir and cfg.index_db

    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    art = ref / "durability.md"
    art.write_text(
        "---\nid: KB-dur\nstatus: stable\ntype: reference-note\n"
        f"sources:\n  - sha256: {'1' * 64}\n---\n\n"
        "# Durability\n\n## Recovery\nDisposable indexes rebuild cleanly from corpus.\n",
        encoding="utf-8",
    )
    art_sha = hashing.sha256_file(str(art))
    mp = str(Path(cfg.manifests_dir) / "m.jsonl")
    manifests.append(
        mp, op="promote", src_abs=None, dst_abs=str(art),
        sha256=art_sha, size_bytes=art.stat().st_size,
        reason="test", stage="promote",
    )

    cold = Path(cfg.held_root) / "orig.md"
    cold.write_text("# Orig\n\nDisposable indexes original transcript.\n", encoding="utf-8")

    cadence.detect(cfg)
    cadence.reindex_step(cfg, apply=True)
    adapter = get_recall_adapter(cfg)

    prov_before = provenance.resolve(cfg.index_db, art_sha)
    rec_before = adapter.recall("disposable indexes", include_cold=True)
    assert prov_before["current"] is True
    assert len(rec_before["hot"]) == 1
    assert len(rec_before["cold"]) == 1

    # Delete BOTH derived index SQLite files
    os.unlink(cfg.index_db)
    os.unlink(LocalSqliteAdapter(cfg).db_path)
    assert not os.path.exists(cfg.index_db)
    assert not os.path.exists(LocalSqliteAdapter(cfg).db_path)

    # Reconstruct solely from Corpus directories + Provenance Ledger
    cadence.detect(cfg)
    cadence.reindex_step(cfg, apply=True)

    prov_after = provenance.resolve(cfg.index_db, art_sha)
    rec_after = adapter.recall("disposable indexes", include_cold=True)
    assert prov_after == prov_before
    assert rec_after == rec_before


def test_req_mnt_02_pyproject_core_dependency_strictly_pyyaml_only():
    # REQ-MNT-02: Python >= 3.10, core dependency strictly PyYAML>=6.0, embeddings isolated
    repo_root = Path(__file__).resolve().parent.parent
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        parsed = tomllib.loads(pyproject_text)
        assert parsed["project"]["requires-python"] == ">=3.10"
        assert parsed["project"]["dependencies"] == ["PyYAML>=6.0"]
        extras = parsed["project"]["optional-dependencies"]
        assert "embeddings" in extras
        assert any(dep.startswith("fastembed") for dep in extras["embeddings"])
        assert any(dep.startswith("sqlite-vec") for dep in extras["embeddings"])
    else:
        assert 'requires-python = ">=3.10"' in pyproject_text
        assert '"PyYAML>=6.0"' in pyproject_text
        assert "embeddings = [" in pyproject_text


def test_missing_fastembed_extra_raises_clear_runtime_error(tmp_path, monkeypatch):
    # Even when [embeddings] is installed in the host venv, missing fastembed fails cleanly.
    monkeypatch.setitem(sys.modules, "fastembed", None)
    cfg = _make_local_cfg(tmp_path, semantic_enabled=True)
    adapter = LocalSqliteAdapter(cfg)
    with pytest.raises(RuntimeError, match="context-engine\\[embeddings\\]"):
        adapter.reindex(apply=True)


def test_sqlite_vec_and_python_cosine_parity_and_real_fastembed_runtime(tmp_path, monkeypatch):
    # Live runtime verification when optional [embeddings] extra is installed.
    pytest.importorskip("fastembed")
    pytest.importorskip("sqlite_vec")

    cfg = _make_local_cfg(tmp_path, semantic_enabled=True)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    docs = {
        "containment.md": (
            "## Containment\n"
            "Quarantine untrusted autonomous agent outputs before mutating durable state.\n"
        ),
        "sqlite_tuning.md": (
            "## SQLite\n"
            "Configure busy_timeout and WAL checkpointing for concurrent readers.\n"
        ),
        "sourdough.md": (
            "## Baking\n"
            "Recipe for baking sourdough bread with wild starter yeast and flour.\n"
        ),
    }
    for fname, body in docs.items():
        (ref / fname).write_text(
            f"---\nid: {fname[:-3]}\nstatus: stable\ntype: reference-note\n"
            f"sources:\n  - sha256: {'E' * 64}\n---\n\n# {fname[:-3]}\n\n{body}",
            encoding="utf-8",
        )

    adapter = LocalSqliteAdapter(cfg)
    rx = adapter.reindex(apply=True)
    assert rx["ok"] is True
    assert rx["semantic_enabled"] is True
    pr = adapter.probe()
    assert pr["available"] is True
    assert pr["embedded_sections"] == 3
    assert pr["sqlite_vec"] is True
    assert "sqlite-vec" in pr["detail"]

    # Zero-lexical-overlap query must rank containment.md #1 using real fastembed + sqlite-vec,
    # creating zero sidecar files in the index directory.
    db_dir = Path(adapter.db_path).parent
    before = sorted(p.name for p in db_dir.iterdir())
    res_vec = adapter.recall("sandboxing LLM actions", include_cold=False)
    after = sorted(p.name for p in db_dir.iterdir())
    assert before == after
    assert res_vec["ok"] is True
    assert res_vec["hot"]
    assert res_vec["hot"][0]["artifact_id"] == "containment"

    # Verify exact ranking parity when sqlite-vec is unavailable (pure-Python fallback)
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    res_py = adapter.recall("sandboxing LLM actions", include_cold=False)
    assert [h["artifact_id"] for h in res_py["hot"]] == [
        h["artifact_id"] for h in res_vec["hot"]
    ]


def test_incremental_embedding_reuse_skips_unchanged_docs_and_reembeds_modified(
    tmp_path, monkeypatch
):
    # Subsequent reindex reuses cached embeddings by (doc_sha256, section_idx, title)
    # and only invokes the embedder for newly added or modified documents.
    from context_engine.adapters import local_sqlite as ls_mod

    calls: list[list[str]] = []

    def fake_factory(_model_name: str):
        def _embed(texts: list[str]) -> list[list[float]]:
            calls.append(list(texts))
            return [[1.0, 0.0, 0.0] for _ in texts]

        return _embed

    monkeypatch.setattr(ls_mod, "_default_fastembed_embedder", fake_factory)

    cfg = _make_local_cfg(tmp_path, semantic_enabled=True)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    doc_a = ref / "a.md"
    doc_b = ref / "b.md"
    for p, title in ((doc_a, "Alpha"), (doc_b, "Beta")):
        p.write_text(
            f"---\nid: {title}\nstatus: stable\ntype: reference-note\n"
            f"sources:\n  - sha256: {'C' * 64}\n---\n\n# {title}\n\n## S\nBody {title}.\n",
            encoding="utf-8",
        )

    # First build embeds both docs
    LocalSqliteAdapter(cfg).reindex(apply=True)
    assert len(calls) == 1
    assert len(calls[0]) == 2

    # Second build with zero changes invokes embedder zero times
    LocalSqliteAdapter(cfg).reindex(apply=True)
    assert len(calls) == 1

    # Modifying one doc embeds only the modified doc
    doc_b.write_text(
        f"---\nid: Beta\nstatus: stable\ntype: reference-note\n"
        f"sources:\n  - sha256: {'D' * 64}\n---\n\n# Beta\n\n## S\nUpdated body Beta.\n",
        encoding="utf-8",
    )
    LocalSqliteAdapter(cfg).reindex(apply=True)
    assert len(calls) == 2
    assert len(calls[1]) == 1
    assert "Updated body Beta." in calls[1][0]


def test_contentless_fts_omits_duplicate_body_storage(tmp_path):
    # Derived recall index uses contentless FTS5 and omits redundant raw body columns
    # since pack compilation hydrates file bytes from disk at compile time.
    from context_engine.adapters.local_sqlite import _open_readonly
    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root and cfg.held_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    (ref / "doc.md").write_text(
        f"---\nid: KB-COMPACT\nstatus: stable\ntype: reference-note\n"
        f"sources:\n  - sha256: {'A' * 64}\n---\n\n# Compact\n\n## Sec\n"
        + ("compactness token " * 200)
        + "\n",
        encoding="utf-8",
    )
    held = Path(cfg.held_root)
    held.mkdir(parents=True, exist_ok=True)
    (held / "cold.md").write_text("# Cold\n" + ("archival payload " * 400) + "\n", encoding="utf-8")

    adapter = LocalSqliteAdapter(cfg)
    rx = adapter.reindex(apply=True)
    assert rx["ok"] is True

    conn = _open_readonly(adapter.db_path, 5000)
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "hot_fts_content" not in tables
        assert "cold_fts_content" not in tables
        hot_cols = {r[1] for r in conn.execute("PRAGMA table_info(hot_sections)")}
        cold_cols = {r[1] for r in conn.execute("PRAGMA table_info(cold_docs)")}
        assert "body" not in hot_cols
        assert "body" not in cold_cols
    finally:
        conn.close()

    rec = adapter.recall("compactness archival", include_cold=True)
    assert rec["ok"] is True
    assert len(rec["hot"]) == 1
    assert len(rec["cold"]) == 1


def test_schema_v1_mismatch_detected_in_probe_and_recall(tmp_path):
    # A pre-Slice-4 local-sqlite@1 DB missing finding_id must be flagged by probe()
    # and return schema_mismatch on recall(), then upgrade cleanly on reindex().
    import sqlite3

    cfg = _make_local_cfg(tmp_path)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True)
    (ref / "doc.md").write_text(
        f"---\nid: KB-MIG\nstatus: stable\ntype: reference-note\n"
        f"sources:\n  - sha256: {'B' * 64}\n---\n\n# Migration\n\n## Sec\nSchema upgrade token.\n",
        encoding="utf-8",
    )

    adapter = LocalSqliteAdapter(cfg)
    db_path = Path(adapter.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta(key, value) VALUES ('schema', 'local-sqlite@1');
            CREATE TABLE hot_sections (section_id INTEGER PRIMARY KEY, embedding BLOB);
            CREATE TABLE cold_docs (cold_id INTEGER PRIMARY KEY, title TEXT);
            """
        )
        conn.commit()
    finally:
        conn.close()

    pr = adapter.probe()
    assert pr["available"] is False
    assert "schema mismatch" in pr["detail"]
    assert "reindex --apply" in pr["detail"]

    rec = adapter.recall("schema upgrade token", include_cold=True)
    assert rec["ok"] is False
    assert rec["error"]["code"] == "schema_mismatch"

    rx = adapter.reindex(apply=True)
    assert rx["ok"] is True
    pr2 = adapter.probe()
    assert pr2["available"] is True
    assert pr2["schema"] == "local-sqlite@2"
    rec2 = adapter.recall("schema upgrade token", include_cold=True)
    assert rec2["ok"] is True
    assert len(rec2["hot"]) == 1
