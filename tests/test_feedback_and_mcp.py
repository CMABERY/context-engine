"""Tests for Slice 4 Cold Tier Feedback Records, audit feedback CLI, and stdio MCP Server.

Covers: REQ-RET-06, REQ-IF-04, REQ-IF-05, REQ-IF-05A, REQ-SEC-05.
"""
from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from context_engine import cli, mcp_server
from context_engine import config as cfg_mod
from context_engine.adapters.local_sqlite import LocalSqliteAdapter
from context_engine.core import feedback, provenance
from context_engine.models import EngineConfig, RecallConfig
from context_engine.utils import hashing, manifests


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Return {rel_posix_path: sha256} for every file under ``root``."""
    snap: dict[str, str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[p.relative_to(root).as_posix()] = hashing.sha256_file(str(p))
    return snap


def _build_corpus(tmp_path: Path, *, with_ingest_root: bool = True) -> tuple[EngineConfig, str]:
    org = tmp_path / "_org"
    live = org / "live"
    hot = org / "_hot"
    ref = hot / "reference"
    inbox = hot / "_inbox"
    held = org / "_held"
    ingest_dir = held / "ingest"
    prov = org / "_provenance"
    for d in (live, ref, inbox, held, prov):
        d.mkdir(parents=True, exist_ok=True)
    if with_ingest_root:
        ingest_dir.mkdir(parents=True, exist_ok=True)

    src = live / "source.md"
    src.write_text("# Source\n\nPrimary governance source material.\n", encoding="utf-8")
    src_sha = hashing.sha256_file(str(src))

    art_int = ref / "governance_note.md"
    art_int.write_text(
        f"---\nid: KB-GOV-1\nstatus: stable\ntype: reference-note\n"
        f"admissibility: internal\nsources:\n  - sha256: {src_sha}\n---\n\n"
        f"# Governance Note\n\n## Isolation\n"
        f"Deterministic governance isolation over read-only MCP boundaries.\n",
        encoding="utf-8",
    )
    art_sec = ref / "secret_note.md"
    art_sec.write_text(
        f"---\nid: KB-SEC-9\nstatus: stable\ntype: reference-note\n"
        f"admissibility: proprietary\nsources:\n  - sha256: {src_sha}\n---\n\n"
        f"# Secret Note\n\n## Isolation\n"
        f"Deterministic governance isolation proprietary secret details.\n",
        encoding="utf-8",
    )

    mp = str(prov / "seed.jsonl")
    manifests.append(
        mp, op="seed", src_abs=str(src), dst_abs=str(src),
        sha256=src_sha, size_bytes=src.stat().st_size, reason="seed", stage="seed",
    )
    provenance.build(
        str(prov), str(prov / "INDEX.sqlite"), [(str(hot), "hot"), (str(held), "cold")]
    )
    cfg = EngineConfig(
        org_root=str(org),
        live_roots=[str(live)],
        hot_root=str(hot),
        inbox_dir=str(inbox),
        held_root=str(held),
        ingest_root=str(ingest_dir) if with_ingest_root else None,
        manifests_dir=str(prov),
        index_db=str(prov / "INDEX.sqlite"),
        recall=RecallConfig(
            backend="local_sqlite",
            db_path=str(prov / "recall.sqlite"),
        ),
    )
    LocalSqliteAdapter(cfg).reindex(apply=True)
    return cfg, src_sha


def _rpc_roundtrip(
    cfg: EngineConfig,
    messages: list[dict],
    *,
    allow_cold_ingest: bool = False,
) -> list[dict]:
    in_buf = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    out_buf = io.StringIO()
    mcp_server.serve_stdio(
        cfg, allow_cold_ingest=allow_cold_ingest, stdin=in_buf, stdout=out_buf
    )
    return [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# REQ-RET-06: Append-only Cold Tier Feedback leaves Hot Tier + recall unchanged
# ---------------------------------------------------------------------------

def test_req_ret_06_ten_not_useful_feedback_records_do_not_change_hot_or_recall(
    tmp_path, capsys
):
    cfg, _ = _build_corpus(tmp_path)
    assert cfg.hot_root and cfg.ingest_root and cfg.manifests_dir
    hot_before = _snapshot_tree(Path(cfg.hot_root))
    adapter = LocalSqliteAdapter(cfg)
    recall_before = adapter.recall("deterministic governance isolation", include_cold=True)

    mp = str(Path(cfg.manifests_dir) / "feedback.jsonl")
    for i in range(10):
        rec = feedback.record_feedback(
            target="KB-GOV-1",
            rating="not_useful",
            note=f"missing example #{i}",
            cold_root=cfg.ingest_root,
            manifest_path=mp,
            hot_root=cfg.hot_root,
        )
        assert rec.advisory is True
        assert rec.is_truth_source is False

    # Reindex after feedback writes and confirm recall ordering + Hot checksums unchanged
    adapter.reindex(apply=True)
    hot_after = _snapshot_tree(Path(cfg.hot_root))
    recall_after = adapter.recall("deterministic governance isolation", include_cold=True)

    assert hot_after == hot_before
    assert recall_after == recall_before

    # CLI `audit feedback --json` surfaces rated item + gap notes cleanly
    cfg_path = tmp_path / "ce.yml"
    cfg_path.write_text(cfg_mod.dump_config(cfg), encoding="utf-8")
    rc = cli.main(["audit", "feedback", "--config", str(cfg_path), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == 10
    assert out["not_useful"] == 10
    assert out["useful"] == 0
    assert out["by_target"][0]["target"] == "KB-GOV-1"
    assert out["by_target"][0]["not_useful"] == 10
    assert len(out["gaps"]) == 10


# ---------------------------------------------------------------------------
# REQ-IF-04: Read-only stdio MCP server (4 read-only tools, zero writes)
# ---------------------------------------------------------------------------

def test_req_if_04_mcp_read_only_tools_and_zero_writes(tmp_path):
    cfg, src_sha = _build_corpus(tmp_path, with_ingest_root=True)
    assert cfg.org_root
    tree_before = _snapshot_tree(Path(cfg.org_root))

    responses = _rpc_roundtrip(
        cfg,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "compile_pack",
                    "arguments": {
                        "project": "Demo",
                        "role": "execution",
                        "task": "deterministic governance isolation",
                        "max_admissibility": "internal",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "recall",
                    "arguments": {
                        "query": "deterministic governance isolation",
                        "max_admissibility": "internal",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "resolve_provenance",
                    "arguments": {"sha256": src_sha},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "audit_hot", "arguments": {}},
            },
        ],
        allow_cold_ingest=False,
    )

    by_id = {r["id"]: r for r in responses}
    assert by_id[1]["result"]["serverInfo"]["name"] == "context-engine"

    # Exactly 4 read-only tools with readOnlyHint=True
    tools = by_id[2]["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "compile_pack",
        "recall",
        "resolve_provenance",
        "audit_hot",
    ]
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)

    # compile_pack redacts proprietary hit
    pack_sc = by_id[3]["result"]["structuredContent"]
    assert by_id[3]["result"]["isError"] is False
    assert pack_sc["excluded_counts"]["hot"] == 1
    assert "KB-SEC-9" not in pack_sc["markdown"]

    # recall filters proprietary hit and reports aggregate excluded_counts
    rec_sc = by_id[4]["result"]["structuredContent"]
    assert by_id[4]["result"]["isError"] is False
    assert rec_sc["excluded_counts"]["hot"] == 1
    assert all(h["artifact_id"] != "KB-SEC-9" for h in rec_sc["hot"])

    # resolve_provenance resolves live digest
    prov_sc = by_id[5]["result"]["structuredContent"]
    assert prov_sc["current"] is True
    assert prov_sc["sha256"] == src_sha

    # audit_hot runs read-only
    audit_sc = by_id[6]["result"]["structuredContent"]
    assert audit_sc["files"] == 2

    # ZERO writes anywhere under org_root (including manifests_dir, index_db, recall.sqlite)
    assert _snapshot_tree(Path(cfg.org_root)) == tree_before


# ---------------------------------------------------------------------------
# REQ-IF-05: Dual gate (--allow-cold-ingest AND configured ingest_root)
# ---------------------------------------------------------------------------

def test_req_if_05_write_tools_omitted_unless_both_flag_and_ingest_root_present(tmp_path):
    # Case 1: ingest_root set, allow_cold_ingest=False -> omitted & rejected
    cfg_with_root, _ = _build_corpus(tmp_path / "c1", with_ingest_root=True)
    res1 = _rpc_roundtrip(
        cfg_with_root,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ingest_finding", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "record_feedback", "arguments": {}},
            },
        ],
        allow_cold_ingest=False,
    )
    names1 = [t["name"] for t in res1[0]["result"]["tools"]]
    assert "ingest_finding" not in names1
    assert "record_feedback" not in names1
    assert "error" in res1[1]
    assert "error" in res1[2]

    # Case 2: ingest_root=None, allow_cold_ingest=True -> omitted & rejected
    cfg_no_root, _ = _build_corpus(tmp_path / "c2", with_ingest_root=False)
    res2 = _rpc_roundtrip(
        cfg_no_root,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ingest_finding", "arguments": {}},
            },
        ],
        allow_cold_ingest=True,
    )
    names2 = [t["name"] for t in res2[0]["result"]["tools"]]
    assert "ingest_finding" not in names2
    assert "record_feedback" not in names2
    assert "error" in res2[1]


# ---------------------------------------------------------------------------
# REQ-IF-05A: Opt-in writes confined beneath ingest_root + 1 ledger row each
# ---------------------------------------------------------------------------

def test_req_if_05a_opt_in_mcp_writes_confined_to_ingest_root_with_ledger_rows(tmp_path):
    cfg, _ = _build_corpus(tmp_path, with_ingest_root=True)
    assert cfg.hot_root and cfg.ingest_root and cfg.manifests_dir
    hot_before = _snapshot_tree(Path(cfg.hot_root))
    manifests_root = Path(cfg.manifests_dir)

    def _total_manifest_rows() -> int:
        count = 0
        for mf in manifests_root.rglob("*.jsonl"):
            count += sum(
                1 for line in mf.read_text(encoding="utf-8").splitlines() if line.strip()
            )
        return count

    rows_before = _total_manifest_rows()

    responses = _rpc_roundtrip(
        cfg,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            # Rejected uncited finding -> isError=True, 0 files, 0 ledger rows
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "ingest_finding",
                    "arguments": {
                        "investigation_id": "INV-MCP",
                        "lede": "Uncited must fail.",
                        "admissibility": "internal",
                        "citations": [],
                    },
                },
            },
            # Accepted finding -> 1 file beneath ingest_root, 1 ledger row
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "ingest_finding",
                    "arguments": {
                        "investigation_id": "INV-MCP",
                        "lede": "Verified external fact from GitHub.",
                        "admissibility": "internal",
                        "citations": [
                            {
                                "title": "Issue 7",
                                "uri": "https://github.com/org/repo/issues/7",
                                "channel": "github",
                                "originated_at": "2026-12-01T00:00:00Z",
                                "fetched_at": "2026-12-10T00:00:00Z",
                            }
                        ],
                    },
                },
            },
            # Accepted feedback -> 1 file beneath ingest_root, 1 ledger row
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "record_feedback",
                    "arguments": {
                        "target": "KB-GOV-1",
                        "rating": "useful",
                        "note": "Directly answered isolation rule.",
                    },
                },
            },
        ],
        allow_cold_ingest=True,
    )
    by_id = {r["id"]: r for r in responses}
    tool_names = [t["name"] for t in by_id[1]["result"]["tools"]]
    assert "ingest_finding" in tool_names
    assert "record_feedback" in tool_names

    # Uncited finding rejected
    assert by_id[2]["result"]["isError"] is True

    # Accepted finding confined under ingest_root
    f_res = by_id[3]["result"]
    assert f_res["isError"] is False
    f_sc = f_res["structuredContent"]
    assert f_sc["advisory"] is True
    assert f_sc["is_truth_source"] is False
    ingest_real = os.path.realpath(cfg.ingest_root)
    assert os.path.commonpath([ingest_real, os.path.realpath(f_sc["cold_path"])]) == ingest_real

    # Accepted feedback confined under ingest_root
    fb_res = by_id[4]["result"]
    assert fb_res["isError"] is False
    fb_sc = fb_res["structuredContent"]
    assert fb_sc["advisory"] is True
    assert fb_sc["is_truth_source"] is False
    assert os.path.commonpath([ingest_real, os.path.realpath(fb_sc["cold_path"])]) == ingest_real

    # Exactly 2 ledger rows added (1 for finding + 1 for feedback; 0 for rejected uncited)
    assert _total_manifest_rows() == rows_before + 2
    # Hot Tier completely untouched
    assert _snapshot_tree(Path(cfg.hot_root)) == hot_before


# ---------------------------------------------------------------------------
# REQ-SEC-05: Zero network socket imports or bindings in context-engine mcp
# ---------------------------------------------------------------------------

def test_req_sec_05_mcp_server_uses_stdio_only_with_zero_network_sockets(tmp_path):
    # 1. Static AST inspection: mcp_server.py imports zero network/socket libraries
    src_path = Path(mcp_server.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "socket",
        "http",
        "ssl",
        "asyncio",
        "urllib",
        "aiohttp",
        "fastapi",
        "uvicorn",
        "starlette",
        "websockets",
    }
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots.isdisjoint(forbidden_roots), (
        f"forbidden network imports found in mcp_server.py: {imported_roots & forbidden_roots}"
    )

    # 2. Runtime subprocess test with Python audit hook confirming zero socket binds/listens
    cfg, _ = _build_corpus(tmp_path)
    cfg_path = tmp_path / "ce.yml"
    cfg_path.write_text(cfg_mod.dump_config(cfg), encoding="utf-8")

    probe_code = (
        "import sys\n"
        "events = []\n"
        "def _hook(ev, _args):\n"
        "    if ev.startswith('socket.'):\n"
        "        events.append(ev)\n"
        "sys.addaudithook(_hook)\n"
        "from context_engine import cli\n"
        f"rc = cli.main(['mcp', '--config', {str(cfg_path)!r}])\n"
        "assert not events, f'unexpected socket audit events: {events}'\n"
        "sys.exit(rc)\n"
    )
    stdin_payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert [t["name"] for t in lines[1]["result"]["tools"]] == [
        "compile_pack",
        "recall",
        "resolve_provenance",
        "audit_hot",
    ]


def test_mcp_ingest_finding_traversal_investigation_id_stays_confined(tmp_path):
    cfg, _ = _build_corpus(tmp_path, with_ingest_root=True)
    assert cfg.ingest_root
    ingest_real = os.path.realpath(cfg.ingest_root)
    responses = _rpc_roundtrip(
        cfg,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ingest_finding",
                    "arguments": {
                        "investigation_id": "../../../outside/escape",
                        "lede": "Traversal characters sanitized.",
                        "admissibility": "internal",
                        "citations": [
                            {
                                "title": "Spec",
                                "uri": "https://example.org/spec",
                                "channel": "web",
                                "originated_at": "2026-12-01T00:00:00Z",
                                "fetched_at": "2026-12-10T00:00:00Z",
                            }
                        ],
                    },
                },
            }
        ],
        allow_cold_ingest=True,
    )
    res = responses[0]["result"]
    assert res["isError"] is False
    cold_path = res["structuredContent"]["cold_path"]
    assert os.path.commonpath([ingest_real, os.path.realpath(cold_path)]) == ingest_real


def test_mcp_resilience_runtime_error_invalid_params_iserror_and_utf8_stdio(
    tmp_path, monkeypatch
):
    import subprocess
    import sys

    from context_engine import config
    from context_engine.adapters.local_sqlite import LocalSqliteAdapter

    # 1. Missing fastembed RuntimeError must NOT kill serve_stdio; server stays alive.
    cfg, _ = _build_corpus(tmp_path, with_ingest_root=False)
    cfg.recall.semantic_enabled = True
    monkeypatch.setitem(sys.modules, "fastembed", None)

    responses = _rpc_roundtrip(
        cfg,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "recall", "arguments": []},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "recall", "arguments": {"query": "containment"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "compile_pack",
                    "arguments": {
                        "project": "Demo",
                        "role": "execution",
                        "task": "containment",
                        "max_hot": -1,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "compile_pack",
                    "arguments": {
                        "project": "Demo",
                        "role": "execution",
                        "task": "containment",
                        "max_hot": True,
                    },
                },
            },
            {"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}},
        ],
    )
    by_id = {r["id"]: r for r in responses}
    assert by_id[1]["error"]["code"] == -32602
    assert by_id[2]["error"]["code"] == -32602
    assert by_id[3]["result"]["isError"] is True
    assert "embeddings" in by_id[3]["result"]["structuredContent"]["error"]
    assert by_id[4]["result"]["isError"] is True
    assert by_id[5]["result"]["isError"] is True
    assert by_id[6]["result"] == {}

    # 2. Failed recall (index missing) sets MCP isError=True while preserving payload
    cfg_missing, _ = _build_corpus(tmp_path / "missing_idx", with_ingest_root=False)
    os.unlink(LocalSqliteAdapter(cfg_missing).db_path)
    r_miss = _rpc_roundtrip(
        cfg_missing,
        [
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "recall", "arguments": {"query": "containment"}},
            }
        ],
    )[0]
    assert r_miss["result"]["isError"] is True
    assert r_miss["result"]["structuredContent"]["ok"] is False

    # 3. Live CLI subprocess preserves non-ASCII UTF-8 over stdio on Linux & Windows
    cfg_path = tmp_path / "utf8_mcp.yml"
    cfg_missing.recall.semantic_enabled = False
    cfg_path.write_text(config.dump_config(cfg_missing), encoding="utf-8")
    req_bytes = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "resolve_provenance",
                    "arguments": {"sha256": "Φ—utf8"},
                },
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "context_engine.cli", "mcp", "--config", str(cfg_path)],
        input=req_bytes,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0
    parsed = json.loads(proc.stdout.decode("utf-8").strip())
    assert parsed["result"]["structuredContent"]["sha256"] == "Φ—UTF8"
