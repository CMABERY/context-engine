"""Tests for Slice 4 Findings, External Citations, Lint, Staleness, Supersession,
Cold Recall Indexing, and Context Pack Staleness Risks.

Covers: REQ-PRV-01, REQ-PRV-02, REQ-PRV-03, REQ-PRV-04, REQ-PRV-05, REQ-PRV-06,
REQ-PRV-07, REQ-RET-03A, REQ-PCK-01A, REQ-PCK-05.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from context_engine.adapters.local_sqlite import LocalSqliteAdapter
from context_engine.core import findings, ingest, provenance, supersede
from context_engine.models import EngineConfig, PackRequest, RecallConfig
from context_engine.packs.compiler import compile_pack, compile_pack_data
from context_engine.utils import hashing


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _valid_external_citation(
    *,
    title: str = "RFC 9110 HTTP Semantics",
    uri: str = "https://httpwg.org/specs/rfc9110.html",
    channel: str = "web",
    originated_at: str = "2026-12-01T10:00:00Z",
    fetched_at: str = "2026-12-08T10:00:00Z",
) -> dict:
    return {
        "title": title,
        "uri": uri,
        "channel": channel,
        "originated_at": originated_at,
        "fetched_at": fetched_at,
    }


def _make_cfg(tmp_path: Path, **overrides) -> EngineConfig:
    org = tmp_path / "_org"
    live = org / "live"
    hot = org / "_hot"
    inbox = hot / "_inbox"
    held = org / "_held"
    sup = held / "superseded"
    ingest_dir = held / "ingest"
    prov = org / "_provenance"
    for d in (live, hot, inbox, held, sup, ingest_dir, prov):
        d.mkdir(parents=True, exist_ok=True)
    return EngineConfig(
        org_root=str(org),
        live_roots=[str(live)],
        hot_root=str(hot),
        inbox_dir=str(inbox),
        held_root=str(held),
        superseded_root=str(sup),
        ingest_root=str(ingest_dir),
        manifests_dir=str(prov),
        index_db=str(prov / "INDEX.sqlite"),
        recall=RecallConfig(
            backend="local_sqlite",
            db_path=str(prov / "recall.sqlite"),
        ),
        **overrides,
    )


# ---------------------------------------------------------------------------
# REQ-PRV-01: Reject empty or malformed Citation list with zero writes
# ---------------------------------------------------------------------------

def test_req_prv_01_rejects_empty_and_malformed_citations_with_zero_writes(tmp_path):
    cold_root = tmp_path / "cold"
    mp = tmp_path / "_prov" / "m.jsonl"

    for bad_cits in ([], None, "https://example.org", [{"title": "missing fields"}]):
        with pytest.raises(findings.FindingError):
            findings.ingest_finding(
                {
                    "investigation_id": "INV-1",
                    "lede": "Uncited claim must fail.",
                    "admissibility": "internal",
                    "citations": bad_cits,
                },
                cold_root=str(cold_root),
                manifest_path=str(mp),
            )

    assert not cold_root.exists()
    assert not mp.exists()


# ---------------------------------------------------------------------------
# REQ-PRV-02: External Citation requires all 5 valid fields + explicit scheme
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("missing_key", ["title", "uri", "channel", "originated_at", "fetched_at"])
def test_req_prv_02_external_citation_missing_any_required_field_rejected(tmp_path, missing_key):
    cit = _valid_external_citation()
    del cit[missing_key]
    with pytest.raises(findings.FindingError):
        findings.ingest_finding(
            {
                "investigation_id": "INV-2",
                "lede": "Check required fields.",
                "admissibility": "internal",
                "citations": [cit],
            },
            cold_root=str(tmp_path / "cold"),
            manifest_path=str(tmp_path / "m.jsonl"),
        )
    assert not (tmp_path / "cold").exists()
    assert not (tmp_path / "m.jsonl").exists()


@pytest.mark.parametrize(
    "bad_uri",
    [
        "example.org/no-scheme",
        "/var/local/file.md",
        "ftp://unsupported.example/file",
        "javascript:alert(1)",
        "https://",
        "https://example.org/has space",
    ],
)
def test_req_prv_02_rejects_schemeless_or_disallowed_uri(tmp_path, bad_uri):
    cit = _valid_external_citation(uri=bad_uri)
    with pytest.raises(findings.FindingError):
        findings.validate_citation(cit)


@pytest.mark.parametrize(
    "bad_ts",
    [
        "2026-12-01",
        "2026-12-01T10:00:00",
        "2026-12-01T10:00:00-07:00",
        "not-a-date",
    ],
)
def test_req_prv_02_rejects_non_utc_or_invalid_timestamps(bad_ts):
    cit = _valid_external_citation(fetched_at=bad_ts)
    with pytest.raises(findings.FindingError):
        findings.validate_citation(cit)


@pytest.mark.parametrize(
    "uri",
    [
        "https://github.com/org/repo/issues/42",
        "http://docs.example.org/spec",
        "urn:isbn:0451450523",
        "git://git.example.org/repo.git",
        "file:///srv/archive/doc.md",
    ],
)
def test_req_prv_02_accepts_all_five_schemes_and_persists_verbatim(tmp_path, uri):
    cit = _valid_external_citation(
        title="Exact Verbatim Title",
        uri=uri,
        channel="github",
        originated_at="2026-12-01T08:15:30Z",
        fetched_at="2026-12-09T12:00:00Z",
    )
    rec = findings.ingest_finding(
        {
            "investigation_id": "INV-SCHEMES",
            "lede": "Valid external URI schemes persist verbatim.",
            "admissibility": "public",
            "citations": [cit],
        },
        cold_root=str(tmp_path / "cold"),
        manifest_path=str(tmp_path / "m.jsonl"),
    )
    stored = json.loads(Path(rec.cold_path).read_text(encoding="utf-8"))
    assert stored["citations"][0] == cit


# ---------------------------------------------------------------------------
# REQ-PRV-03: Case-insensitive 64-hex input -> canonical UPPERCASE storage
# ---------------------------------------------------------------------------

def test_req_prv_03_lowercase_sha256_normalized_uppercase_in_finding_and_feed_evidence(tmp_path):
    lower_sha = "a1b2c3d4" * 8
    upper_sha = lower_sha.upper()

    # 1. Finding local citation
    f_mp = tmp_path / "finding_m.jsonl"
    f_rec = findings.ingest_finding(
        {
            "investigation_id": "INV-HEX",
            "lede": "Local artifact citation digest check.",
            "admissibility": "internal",
            "citations": [{"sha256": lower_sha, "title": "Local Source"}],
        },
        cold_root=str(tmp_path / "cold_findings"),
        manifest_path=str(f_mp),
    )
    f_doc = json.loads(Path(f_rec.cold_path).read_text(encoding="utf-8"))
    assert f_doc["citations"][0]["sha256"] == upper_sha
    assert f_doc["sources"][0]["sha256"] == upper_sha
    f_ledger = _read_jsonl(f_mp)
    assert len(f_ledger) == 1
    assert f_ledger[0]["sha256"] == f_rec.sha256.upper()
    assert upper_sha in f_ledger[0]["reason"]

    # 2. Feed Evidence parity
    fe_mp = tmp_path / "feed_m.jsonl"
    fe_receipts = ingest.ingest(
        [
            ingest.FeedEvidence(
                kind="decision",
                work_unit_id="wu-hex",
                source_ref="decisions/DR-001.md",
                sha256=lower_sha,
                summary="Lowercase digest feed test.",
            )
        ],
        provenance=ingest.IngestProvenance(
            cold_root=str(tmp_path / "cold_feed"),
            manifest_path=str(fe_mp),
        ),
    )
    fe_doc = json.loads(Path(fe_receipts[0].cold_path).read_text(encoding="utf-8"))
    assert fe_doc["sources"][0]["sha256"] == upper_sha
    fe_ledger = _read_jsonl(fe_mp)
    assert len(fe_ledger) == 1
    assert fe_ledger[0]["sha256"] == fe_receipts[0].evidence_sha256.upper()
    assert upper_sha in fe_ledger[0]["reason"]


# ---------------------------------------------------------------------------
# REQ-PRV-04 + owner-approved explicit admissibility + idempotency
# ---------------------------------------------------------------------------

def test_req_prv_04_immutable_idempotent_finding_and_explicit_admissibility_required(tmp_path):
    cold_root = tmp_path / "cold"
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    mp = tmp_path / "m.jsonl"

    # Missing explicit admissibility -> rejected with zero writes
    with pytest.raises(findings.FindingError, match="admissibility"):
        findings.ingest_finding(
            {
                "investigation_id": "INV-ADM",
                "lede": "No admissibility must fail.",
                "citations": [_valid_external_citation()],
            },
            cold_root=str(cold_root),
            manifest_path=str(mp),
            hot_root=str(hot_root),
        )
    assert not cold_root.exists()
    assert not mp.exists()

    # cold_root inside hot_root -> rejected with zero writes
    with pytest.raises(findings.FindingError, match="hot_root"):
        findings.ingest_finding(
            {
                "investigation_id": "INV-ADM",
                "lede": "Cannot write into hot_root.",
                "admissibility": "internal",
                "citations": [_valid_external_citation()],
            },
            cold_root=str(hot_root / "sub"),
            manifest_path=str(mp),
            hot_root=str(hot_root),
        )
    assert not (hot_root / "sub").exists()

    payload = {
        "investigation_id": "INV-42",
        "lede": "Idempotent research finding.",
        "detail": "Verified against primary spec.",
        "admissibility": "internal",
        "citations": [_valid_external_citation()],
    }
    r1 = findings.ingest_finding(
        payload, cold_root=str(cold_root), manifest_path=str(mp), hot_root=str(hot_root)
    )
    r2 = findings.ingest_finding(
        payload, cold_root=str(cold_root), manifest_path=str(mp), hot_root=str(hot_root)
    )

    assert r1.duplicate is False
    assert r2.duplicate is True
    assert r1.cold_path == r2.cold_path
    assert r1.sha256 == r2.sha256
    assert r1.finding_id == r2.finding_id
    assert r1.advisory is True
    assert r1.is_truth_source is False

    written_files = list(cold_root.glob("*.json"))
    assert len(written_files) == 1
    doc = json.loads(written_files[0].read_text(encoding="utf-8"))
    assert doc["schema"] == "context-engine/finding@1"
    assert doc["advisory"] is True
    assert doc["is_truth_source"] is False
    assert doc["investigation_id"] == "INV-42"
    assert len(_read_jsonl(mp)) == 1

# ---------------------------------------------------------------------------
# REQ-PRV-05 / TBR-5: Finding length lint (240 / 1,200 defaults; warn only)
# ---------------------------------------------------------------------------

def test_req_prv_05_finding_length_lint_rules(tmp_path):
    # Within limits -> 0 lint flags
    clean = {
        "investigation_id": "INV-LINT",
        "lede": "Short concise lede.",
        "detail": "Concise detail.",
        "admissibility": "internal",
        "citations": [_valid_external_citation()],
    }
    assert findings.lint_finding(clean) == []

    # Exceeding lede (>240) and detail (>1200) -> explicit warning codes, still accepted
    over = {
        "investigation_id": "INV-LINT",
        "lede": "L" * 241,
        "detail": "D" * 1201,
        "admissibility": "internal",
        "citations": [_valid_external_citation()],
    }
    flags = findings.lint_finding(over)
    rules = {f["rule"] for f in flags}
    assert rules == {"finding:lede_over_chars", "finding:detail_over_chars"}
    assert all(f["severity"] == "warning" for f in flags)

    rec = findings.ingest_finding(
        over, cold_root=str(tmp_path / "cold"), manifest_path=str(tmp_path / "m.jsonl")
    )
    assert {w["rule"] for w in rec.warnings} == {
        "finding:lede_over_chars",
        "finding:detail_over_chars",
    }
    assert Path(rec.cold_path).is_file()


# ---------------------------------------------------------------------------
# REQ-PRV-06 / TBR-4: Citation staleness evaluation
# ---------------------------------------------------------------------------

def test_req_prv_06_citation_staleness_against_max_age_days():
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    # 10 days old under 7d TTL -> stale=True
    stale_res = findings.evaluate_citation_staleness(
        [_valid_external_citation(fetched_at="2026-11-30T12:00:00Z")],
        max_age_days=7,
        now=now,
    )
    assert stale_res["stale"] is True
    assert stale_res["fetched_at"] == "2026-11-30T12:00:00Z"

    # 2 days old under 7d TTL -> stale=False
    fresh_res = findings.evaluate_citation_staleness(
        [_valid_external_citation(fetched_at="2026-12-08T12:00:00Z")],
        max_age_days=7,
        now=now,
    )
    assert fresh_res["stale"] is False
    assert fresh_res["fetched_at"] == "2026-12-08T12:00:00Z"


# ---------------------------------------------------------------------------
# REQ-PRV-07: Supersede-not-erase for both Markdown Artifact and JSON Finding
# ---------------------------------------------------------------------------

def test_req_prv_07_supersede_artifact_and_finding_retains_cold_sha_resolvability(tmp_path):
    cfg = _make_cfg(tmp_path)
    assert cfg.hot_root and cfg.superseded_root and cfg.manifests_dir and cfg.index_db
    assert cfg.ingest_root
    mp = str(Path(cfg.manifests_dir) / "supersede.jsonl")

    # 1. Markdown Artifact supersession
    hot_ref = Path(cfg.hot_root) / "reference"
    hot_ref.mkdir(parents=True)
    old_art = hot_ref / "policy_v1.md"
    new_art = hot_ref / "policy_v2.md"
    old_art.write_text(
        f"---\nid: KB-POL-1\nstatus: stable\ntype: doctrine\nadmissibility: internal\n"
        f"sources:\n  - sha256: {'1' * 64}\n---\n\n# Policy V1\n\n## Rule\nOld rule.\n",
        encoding="utf-8",
    )
    new_art.write_text(
        f"---\nid: KB-POL-2\nstatus: stable\ntype: doctrine\nadmissibility: internal\n"
        f"sources:\n  - sha256: {'2' * 64}\n---\n\n# Policy V2\n\n## Rule\nNew rule.\n",
        encoding="utf-8",
    )
    old_art_sha = hashing.sha256_file(str(old_art))

    res_art = supersede.supersede_record(
        str(old_art),
        str(new_art),
        src_root=cfg.hot_root,
        cold_root=cfg.superseded_root,
        manifest_path=mp,
    )
    assert res_art["status"] == "superseded"
    assert not old_art.exists()
    assert Path(res_art["cold_path"]).is_file()
    assert old_art_sha in new_art.read_text(encoding="utf-8")
    assert "supersedes" in new_art.read_text(encoding="utf-8")

    # 2. JSON Finding supersession
    f_old = findings.ingest_finding(
        {
            "investigation_id": "INV-SUP",
            "finding_id": "FND-OLD",
            "lede": "Initial hypothesis.",
            "admissibility": "internal",
            "citations": [_valid_external_citation()],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    f_new = findings.ingest_finding(
        {
            "investigation_id": "INV-SUP",
            "finding_id": "FND-NEW",
            "lede": "Updated verified finding.",
            "admissibility": "internal",
            "citations": [_valid_external_citation(fetched_at="2026-12-09T10:00:00Z")],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    res_fnd = supersede.supersede_record(
        f_old.cold_path,
        f_new.cold_path,
        src_root=cfg.ingest_root,
        cold_root=cfg.superseded_root,
        manifest_path=mp,
    )
    assert not Path(f_old.cold_path).exists()
    assert Path(res_fnd["cold_path"]).is_file()
    new_fnd_doc = json.loads(Path(f_new.cold_path).read_text(encoding="utf-8"))
    assert new_fnd_doc["supersedes"] == f_old.sha256

    # Rebuild provenance index and verify BOTH superseded records resolve to Cold Tier
    provenance.build(cfg.manifests_dir, cfg.index_db, cfg.effective_tier_rules())
    prov_art = provenance.resolve(cfg.index_db, old_art_sha)
    assert prov_art["current"] is True
    assert prov_art["tier"] == "cold"

    prov_fnd = provenance.resolve(cfg.index_db, f_old.sha256)
    assert prov_fnd["current"] is True
    assert prov_fnd["tier"] == "cold"


# ---------------------------------------------------------------------------
# REQ-RET-03A, REQ-PCK-01A, REQ-PCK-05: Cold recall of finding@1 + staleness Risks
# ---------------------------------------------------------------------------

def test_req_ret_03a_pck_01a_pck_05_local_recall_and_pack_staleness_risks(tmp_path):
    cfg = _make_cfg(tmp_path, citation_max_age_days=7)
    assert cfg.ingest_root and cfg.manifests_dir and cfg.hot_root
    mp = str(Path(cfg.manifests_dir) / "findings.jsonl")

    stale_ts = "2026-11-25T09:00:00Z"  # 15 days before evaluation now
    fresh_ts = "2026-12-09T09:00:00Z"  # 1 day before evaluation now
    eval_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    rec_stale = findings.ingest_finding(
        {
            "investigation_id": "INV-QUORUM",
            "finding_id": "FND-STALE-99",
            "lede": "Beryllium quorum lease expiration timing observation.",
            "detail": "External cluster docs specify 30s lease.",
            "admissibility": "internal",
            "citations": [_valid_external_citation(fetched_at=stale_ts)],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    rec_fresh = findings.ingest_finding(
        {
            "investigation_id": "INV-COBALT",
            "finding_id": "FND-FRESH-01",
            "lede": "Cobalt snapshot compaction cadence note.",
            "admissibility": "internal",
            "citations": [_valid_external_citation(fetched_at=fresh_ts)],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    # Proprietary stale finding must be excluded under internal pack with ZERO leak in Risks
    findings.ingest_finding(
        {
            "investigation_id": "INV-SECRET",
            "finding_id": "FND-SECRET-LEAK-CHECK",
            "lede": "Beryllium quorum confidential secret strategy.",
            "admissibility": "proprietary",
            "citations": [_valid_external_citation(fetched_at="2026-10-01T00:00:00Z")],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )

    adapter = LocalSqliteAdapter(cfg)
    adapter.reindex(apply=True)

    # REQ-RET-03A: cold query for unique lede term returns finding@1 with sha256,
    # investigation_id, and Citation metadata
    raw = adapter.recall("beryllium quorum lease", include_cold=True)
    assert raw["ok"] is True
    cold_by_id = {h.get("finding_id"): h for h in raw["cold"]}
    assert "FND-STALE-99" in cold_by_id
    hit = cold_by_id["FND-STALE-99"]
    assert hit["schema"] == "context-engine/finding@1"
    assert hit["sha256"] == rec_stale.sha256
    assert hit["investigation_id"] == "INV-QUORUM"
    assert hit["citations"][0]["fetched_at"] == stale_ts

    # REQ-PCK-01A & REQ-PCK-05: compiling a research pack attaches stale=True + fetched_at
    # and emits explicit risk entry containing finding_id + fetched_at (while redacting secret)
    pack_data = compile_pack_data(
        PackRequest(
            project="Demo",
            role="research",
            task="beryllium quorum lease",
            max_admissibility="internal",
        ),
        config=cfg,
        now=eval_now,
    )
    assert pack_data["excluded_counts"]["cold"] == 1
    assert len(pack_data["cold"]) == 1
    cold_hit = pack_data["cold"][0]
    assert cold_hit["finding_id"] == "FND-STALE-99"
    assert cold_hit["stale"] is True
    assert cold_hit["fetched_at"] == stale_ts
    assert any("FND-STALE-99" in r and stale_ts in r for r in pack_data["risks"])
    assert "FND-STALE-99" in pack_data["markdown"]
    assert stale_ts in pack_data["markdown"]
    # Zero leak of excluded proprietary finding
    assert "FND-SECRET-LEAK-CHECK" not in pack_data["markdown"]
    assert "2026-10-01T00:00:00Z" not in pack_data["markdown"]

    # Fresh finding -> stale=False, zero stale risk lines
    fresh_data = compile_pack_data(
        PackRequest(
            project="Demo",
            role="research",
            task="cobalt snapshot compaction",
            max_admissibility="internal",
        ),
        config=cfg,
        now=eval_now,
    )
    assert len(fresh_data["cold"]) == 1
    assert fresh_data["cold"][0]["finding_id"] == rec_fresh.finding_id
    assert fresh_data["cold"][0]["stale"] is False
    assert not any("Stale external citation" in r for r in fresh_data["risks"])

    # compile_pack also forwards `now` cleanly
    md = compile_pack(
        PackRequest(
            project="Demo",
            role="research",
            task="beryllium quorum lease",
            max_admissibility="internal",
        ),
        config=cfg,
        now=eval_now,
    )
    assert "FND-STALE-99" in md and stale_ts in md


def test_req_pck_01a_pck_05_hot_markdown_artifact_with_yaml_datetime_citations(tmp_path):
    # PyYAML parses unquoted ISO-8601 timestamps into datetime objects; verify
    # hot Markdown artifacts with external citations attach stale=True, serialize
    # cleanly to JSON, and emit explicit Risks lines.
    cfg = _make_cfg(tmp_path, citation_max_age_days=7)
    assert cfg.hot_root
    ref = Path(cfg.hot_root) / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    stale_ts = "2026-11-20T08:00:00Z"
    (ref / "external_art.md").write_text(
        f"---\nid: KB-EXT-7\nstatus: stable\ntype: reference-note\nadmissibility: internal\n"
        f"sources:\n  - sha256: {'9' * 64}\n"
        f"citations:\n  - title: Upstream RFC\n    uri: https://example.org/rfc\n"
        f"    channel: web\n    originated_at: 2026-11-01T00:00:00Z\n"
        f"    fetched_at: {stale_ts}\n---\n\n# External Art\n\n## Details\n"
        f"Zirconium telemetry protocol specification details.\n",
        encoding="utf-8",
    )
    LocalSqliteAdapter(cfg).reindex(apply=True)

    eval_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    data = compile_pack_data(
        PackRequest(
            project="Demo",
            role="execution",
            task="zirconium telemetry protocol",
            max_admissibility="internal",
        ),
        config=cfg,
        now=eval_now,
    )
    assert len(data["hot"]) == 1
    assert data["hot"][0]["stale"] is True
    assert data["hot"][0]["fetched_at"] == stale_ts
    assert any("KB-EXT-7" in r and stale_ts in r for r in data["risks"])
    # Must serialize cleanly to JSON (pack --json / MCP compile_pack)
    serialized = json.dumps(data)
    assert stale_ts in serialized


def test_finding_datetime_canonical_unparseable_fetched_at_non_str_and_rollback(
    tmp_path, monkeypatch
):
    # 1. Python UTC datetime normalizes to canonical '...Z' string
    dt_orig = datetime(2026, 12, 1, 8, 30, 0, tzinfo=timezone.utc)
    dt_fetch = datetime(2026, 12, 10, 9, 15, 0, tzinfo=timezone.utc)
    norm = findings.validate_citation(
        {
            "title": "RFC",
            "uri": "https://example.org/rfc",
            "channel": "web",
            "originated_at": dt_orig,
            "fetched_at": dt_fetch,
        }
    )
    assert norm["originated_at"] == "2026-12-01T08:30:00Z"
    assert norm["fetched_at"] == "2026-12-10T09:15:00Z"

    # 2. Unparseable fetched_at marks stale=True and preserves raw string (not None/'unknown')
    st = findings.evaluate_citation_staleness(
        [
            {
                "title": "Bad",
                "uri": "https://example.org/bad",
                "fetched_at": "2026-12-01T10:00-07:00",
            }
        ],
        max_age_days=7,
    )
    assert st["stale"] is True
    assert st["fetched_at"] == "2026-12-01T10:00-07:00"

    # 3. Non-string text fields rejected cleanly
    for bad_field in (
        {"investigation_id": 123},
        {"lede": ["not", "a", "string"]},
        {"detail": {"nested": 1}},
        {"tags": ["ok", 42]},
    ):
        payload = {
            "investigation_id": "INV-1",
            "lede": "Valid lede.",
            "admissibility": "internal",
            "citations": [_valid_external_citation()],
            **bad_field,
        }
        with pytest.raises(findings.FindingError):
            findings.Finding.from_dict(payload)

    # 4. Failed manifests.append rolls back newly written finding file (no unlogged duplicate)
    from context_engine.utils import manifests as manifests_mod

    cfg = _make_cfg(tmp_path)
    assert cfg.ingest_root and cfg.manifests_dir and cfg.hot_root
    mp = str(Path(cfg.manifests_dir) / "fail.jsonl")
    orig_append = manifests_mod.append

    def boom(*_args, **_kwargs):
        raise OSError("simulated ledger disk full")

    monkeypatch.setattr(manifests_mod, "append", boom)
    with pytest.raises(OSError, match="simulated ledger disk full"):
        findings.ingest_finding(
            {
                "investigation_id": "INV-ROLLBACK",
                "lede": "Rollback test.",
                "admissibility": "internal",
                "citations": [_valid_external_citation()],
            },
            cold_root=cfg.ingest_root,
            manifest_path=mp,
            hot_root=cfg.hot_root,
        )
    assert list(Path(cfg.ingest_root).glob("*.json")) == []
    monkeypatch.setattr(manifests_mod, "append", orig_append)


def test_supersede_moves_old_before_mutating_new_preserves_immutable_finding_and_md_citations(
    tmp_path, monkeypatch
):
    from context_engine.core import supersede as sup_mod

    cfg = _make_cfg(tmp_path)
    assert cfg.ingest_root and cfg.superseded_root and cfg.manifests_dir and cfg.hot_root
    mp = str(Path(cfg.manifests_dir) / "sup.jsonl")

    f_old = findings.ingest_finding(
        {
            "investigation_id": "INV-IMM",
            "finding_id": "FND-V1",
            "lede": "First version.",
            "admissibility": "internal",
            "citations": [_valid_external_citation()],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    f_new_unlinked = findings.ingest_finding(
        {
            "investigation_id": "INV-IMM",
            "finding_id": "FND-V2-UNLINKED",
            "lede": "Unlinked replacement.",
            "admissibility": "internal",
            "citations": [_valid_external_citation(fetched_at="2026-12-09T00:00:00Z")],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    before_bytes = Path(f_new_unlinked.cold_path).read_bytes()

    # If cold move fails, new_path MUST remain byte-identical (no partial mutation).
    monkeypatch.setattr(
        sup_mod,
        "execute_safe_cold_move",
        lambda *_a, **_kw: {"action": "skip", "reason": "collision"},
    )
    with pytest.raises(supersede.SupersedeError, match="collision"):
        supersede.supersede_record(
            f_old.cold_path,
            f_new_unlinked.cold_path,
            src_root=cfg.ingest_root,
            cold_root=cfg.superseded_root,
            manifest_path=mp,
        )
    assert Path(f_new_unlinked.cold_path).read_bytes() == before_bytes
    monkeypatch.undo()

    # Pre-linked immutable finding@1 (supersedes already set) is NOT rewritten on supersede.
    f_new_imm = findings.ingest_finding(
        {
            "investigation_id": "INV-IMM",
            "finding_id": "FND-V2-IMM",
            "lede": "Pre-linked immutable replacement.",
            "admissibility": "internal",
            "supersedes": f_old.sha256,
            "citations": [_valid_external_citation(fetched_at="2026-12-09T00:00:00Z")],
        },
        cold_root=cfg.ingest_root,
        manifest_path=mp,
        hot_root=cfg.hot_root,
    )
    imm_bytes_before = Path(f_new_imm.cold_path).read_bytes()
    res = supersede.supersede_record(
        f_old.cold_path,
        f_new_imm.cold_path,
        src_root=cfg.ingest_root,
        cold_root=cfg.superseded_root,
        manifest_path=mp,
    )
    assert res["new_sha256"] == f_new_imm.sha256
    assert Path(f_new_imm.cold_path).read_bytes() == imm_bytes_before

    # Markdown hit rendering surfaces finding_id, fetched_at, and external citation URI
    LocalSqliteAdapter(cfg).reindex(apply=True)
    md = compile_pack_data(
        PackRequest(
            project="Demo",
            role="research",
            task="pre-linked immutable replacement",
            max_admissibility="internal",
        ),
        config=cfg,
        now=datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc),
    )["markdown"]
    assert "FND-V2-IMM" in md
    assert "https://httpwg.org/specs/rfc9110.html" in md
    assert "2026-12-09T00:00:00Z" in md
