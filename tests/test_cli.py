"""CLI smoke tests against synthetic fixtures — doctor, pack, read-only commands,
and the fail-safe refusal on mutating commands without a configured corpus."""
import os

from context_engine import config
from context_engine.cli import main


def _write_config(cfg, tmp_path):
    path = tmp_path / "context-engine.yml"
    path.write_text(config.dump_config(cfg), encoding="utf-8")
    return str(path)


def test_doctor_runs(capsys):
    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "context-engine" in out
    assert "doctor status" in out


def test_doctor_json(capsys):
    rc = main(["doctor", "--json"])
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert '"python"' in out


def test_pack_writes_file(tmp_path, capsys):
    out_file = tmp_path / "pack.md"
    rc = main(["pack", "--project", "Demo", "--role", "execution",
               "--task", "do the thing", "--out", str(out_file)])
    assert rc == 0
    content = out_file.read_text(encoding="utf-8")
    assert "# Context Pack — Demo / execution" in content
    assert "## Next action" in content


def test_pack_uses_project_config_defaults(tmp_path):
    project_cfg = tmp_path / "project-config.yml"
    project_cfg.write_text(
        "\n".join([
            "project: ResearchKB",
            "objective: Synthesize governed research.",
            "packs:",
            "  defaults:",
            "    max_hot: 4",
            "    max_cold: 1",
            "  roles:",
            "    synthesis:",
            "      max_hot: 2",
            "exclusions:",
            "  - Uncited claims.",
            "assumptions:",
            "  - Hot claims cite cold evidence.",
        ]),
        encoding="utf-8",
    )
    out_file = tmp_path / "pack.md"

    rc = main([
        "pack", "--project-config", str(project_cfg), "--role", "synthesis",
        "--task", "write a memo", "--out", str(out_file)])

    assert rc == 0
    content = out_file.read_text(encoding="utf-8")
    assert "# Context Pack — ResearchKB / synthesis" in content
    assert "Synthesize governed research." in content
    assert "Uncited claims." in content
    assert "Hot claims cite cold evidence." in content


def test_pack_unknown_role(capsys):
    rc = main(["pack", "--project", "P", "--role", "bogus", "--task", "t"])
    assert rc == 2


def test_pack_invalid_max_admissibility_exits_2_and_uppercase_normalizes(tmp_path, capsys):
    # REQ-SEC-01 Verification #3
    rc_bad = main([
        "pack", "--project", "P", "--role", "execution", "--task", "t",
        "--max-admissibility", "publci",
    ])
    assert rc_bad == 2

    rc_empty = main([
        "pack", "--project", "P", "--role", "execution", "--task", "t",
        "--max-admissibility", "",
    ])
    assert rc_empty == 2

    out_file = tmp_path / "pub.md"
    rc_upper = main([
        "pack", "--project", "P", "--role", "execution", "--task", "t",
        "--max-admissibility", "PUBLIC", "--out", str(out_file),
    ])
    assert rc_upper == 0
    assert out_file.exists()

    # Invalid project-config max_admissibility and valid project-config + invalid CLI override
    bad_pcfg = tmp_path / "bad_pcfg.yml"
    bad_pcfg.write_text(
        "project: P\npacks:\n  defaults:\n    max_admissibility: publci\n",
        encoding="utf-8",
    )
    assert main([
        "pack", "--project-config", str(bad_pcfg), "--role", "execution", "--task", "t",
    ]) == 2

    good_pcfg = tmp_path / "good_pcfg.yml"
    good_pcfg.write_text(
        "project: P\npacks:\n  defaults:\n    max_admissibility: internal\n",
        encoding="utf-8",
    )
    assert main([
        "pack", "--project-config", str(good_pcfg), "--role", "execution", "--task", "t",
        "--max-admissibility", "publci",
    ]) == 2


def test_delta_without_config_refuses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no discoverable config here
    rc = main(["delta"])
    assert rc == 2  # ConfigError -> exit 2


def test_delta_with_config(tmp_path, synth_corpus):
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    with open(os.path.join(live, "a.md"), "w", encoding="utf-8") as fh:
        fh.write("# a\n\n## s\nbody\n")
    cfg_path = _write_config(cfg, tmp_path)
    rc = main(["delta", "--config", cfg_path, "--json"])
    assert rc == 0


def test_observe_with_config(tmp_path, synth_corpus, capsys):
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    with open(os.path.join(live, "a.md"), "w", encoding="utf-8") as fh:
        fh.write("# a\n\n## s\nbody\n")
    cfg_path = _write_config(cfg, tmp_path)
    rc = main(["observe", "--config", cfg_path])
    assert rc == 0


def test_cadence_dry_run_with_config(tmp_path, synth_corpus, capsys):
    cfg, _ = synth_corpus
    cfg_path = _write_config(cfg, tmp_path)
    rc = main(["cadence", "--dry-run", "--config", cfg_path])
    assert rc == 0
    assert "cadence DRY-RUN" in capsys.readouterr().out


def test_baseline_apply_without_config_refuses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc = main(["baseline", "--apply"])
    assert rc == 2


def test_cadence_apply_refuses_non_sqlite_index(tmp_path, synth_corpus, capsys):
    cfg, _ = synth_corpus
    # index_db misconfigured to point at a real (non-db) file -> clean refusal.
    with open(cfg.index_db, "w", encoding="utf-8") as fh:
        fh.write("not a database")
    cfg_path = _write_config(cfg, tmp_path)
    rc = main(["cadence", "--apply", "--config", cfg_path])
    assert rc == 2  # clean exit, not an uncaught traceback
    assert "non-sqlite" in capsys.readouterr().err
    # the file was preserved
    with open(cfg.index_db, encoding="utf-8") as fh:
        assert fh.read() == "not a database"


def test_audit_hot_with_config(tmp_path, synth_corpus):
    cfg, _ = synth_corpus
    # one clean artifact -> PASS
    ref = os.path.join(cfg.hot_root, "reference")
    os.makedirs(ref, exist_ok=True)
    with open(os.path.join(ref, "good.md"), "w", encoding="utf-8") as fh:
        fh.write("---\nid: KB-g\nstatus: seeded\ntype: reference-note\n"
                 "sources:\n  - sha256: AB\n---\n\n# G\n\n## S\nshort\n")
    cfg_path = _write_config(cfg, tmp_path)
    rc = main(["audit", "hot", "--config", cfg_path])
    assert rc == 0


def _write_exec(path, py_body: str) -> str:
    import stat
    import sys

    if sys.platform == "win32":
        py_file = path.with_suffix(".py")
        py_file.write_text(py_body, encoding="utf-8")
        cmd_file = path.with_suffix(".cmd")
        cmd_file.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n',
            encoding="utf-8",
        )
        return str(cmd_file)
    path.write_text(f"#!{sys.executable}\n{py_body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)

def test_readonly_and_dry_run_commands_perform_zero_writes_to_corpus(tmp_path):
    # REQ-IF-01: doctor, observe, delta, audit, pack, dry-run baseline, dry-run cadence
    # create zero files or directories under configured Corpus paths (even when manifests_dir
    # does not exist and org_root is read-only).
    from context_engine.models import EngineConfig

    org = tmp_path / "_org"
    live = org / "live"
    hot = org / "_hot"
    held = org / "_held"
    ref = hot / "reference"
    live.mkdir(parents=True)
    ref.mkdir(parents=True)
    held.mkdir(parents=True)
    (live / "doc.md").write_text("# Doc\n\n## S\nbody\n", encoding="utf-8")
    (ref / "good.md").write_text(
        "---\nid: KB-g\nstatus: seeded\ntype: reference-note\n"
        f"sources:\n  - sha256: {'A' * 64}\n---\n\n# G\n\n## S\nshort\n",
        encoding="utf-8",
    )
    missing_manifests = org / "_provenance_nonexistent"
    cfg = EngineConfig(
        org_root=str(org),
        live_roots=[str(live)],
        hot_root=str(hot),
        held_root=str(held),
        inbox_dir=str(hot / "_inbox"),
        manifests_dir=str(missing_manifests),
        index_db=str(missing_manifests / "INDEX.sqlite"),
    )
    cfg_path = _write_config(cfg, tmp_path)

    def _snapshot(root):
        entries = []
        for dp, dns, fns in os.walk(root):
            entries.append((dp, sorted(dns), sorted(fns)))
        return sorted(entries)

    before = _snapshot(org)
    # Make corpus directories read-only to prove OS-level zero writes
    dirs_to_lock = [org, live, hot, ref, held]
    for d in reversed(dirs_to_lock):
        d.chmod(0o555)
    try:
        assert main(["doctor", "--config", cfg_path]) in (0, 1)
        assert main(["observe", "--config", cfg_path]) == 0
        assert main(["delta", "--config", cfg_path]) == 0
        assert main(["audit", "hot", "--config", cfg_path]) == 0
        assert main(["pack", "--project", "P", "--role", "execution",
                     "--task", "t", "--config", cfg_path]) == 0
        assert main(["baseline", "--config", cfg_path]) == 0
        assert main(["cadence", "--dry-run", "--config", cfg_path]) == 0
    finally:
        for d in dirs_to_lock:
            d.chmod(0o755)

    assert not missing_manifests.exists()
    assert _snapshot(org) == before


def test_cadence_and_baseline_apply_reject_missing_held_root_exit_2(tmp_path, synth_corpus):
    # REQ-IF-02: held_root=None -> ConfigError / exit status 2
    cfg, _ = synth_corpus
    cfg_no_held = cfg.with_overrides(held_root=None)
    cfg_path = _write_config(cfg_no_held, tmp_path)
    assert main(["cadence", "--apply", "--config", cfg_path]) == 2
    assert main(["baseline", "--apply", "--config", cfg_path]) == 2


def test_all_subcommands_emit_valid_json_and_pack_json_redacts_exclusions(
    tmp_path, synth_corpus, capsys
):
    # REQ-IF-03 & REQ-IF-03B: valid JSON on --json for every subcommand, and
    # pack --json enforces REQ-PCK-03 aggregate-only redaction.
    import json

    from context_engine.models import QmdConfig
    from context_engine.utils import hashing

    cfg, _ = synth_corpus
    hot_ref = os.path.join(cfg.hot_root, "reference")
    os.makedirs(hot_ref, exist_ok=True)
    pub_file = os.path.join(hot_ref, "public-ok.md")
    with open(pub_file, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-PUB-1\nstatus: seeded\ntype: reference-note\n"
            f"admissibility: internal\nsources:\n  - sha256: {'B' * 64}\n---\n\n"
            "# Public OK\n\n## S\nAllowed content.\n"
        )
    secret_file = os.path.join(hot_ref, "secret-merger-plan.md")
    with open(secret_file, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-SECRET-1\nstatus: seeded\ntype: reference-note\n"
            f"admissibility: proprietary\nsources:\n  - sha256: {'C' * 64}\n---\n\n"
            "# Secret Merger\n\n## S\nRestricted snippet.\n"
        )
    secret_sha = hashing.sha256_file(secret_file)

    hot_hits = json.dumps([
        {"file": "qmd://hot/reference/public-ok.md", "score": 0.92},
        {"file": "qmd://hot/reference/secret-merger-plan.md", "score": 0.88},
        {"file": "qmd://unmapped/ghost.md", "score": 0.70},
    ])
    mock_qmd = _write_exec(
        tmp_path / "mock_qmd",
        (
            "import sys\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--version':\n"
            "    print('qmd 1.0.0')\n"
            "    sys.exit(0)\n"
            f"print({hot_hits!r})\n"
        ),
    )
    cfg = cfg.with_overrides(
        qmd=QmdConfig(
            bin=mock_qmd,
            cwd=str(tmp_path),
            collection_roots={"hot": cfg.hot_root},
        )
    )
    cfg_path = _write_config(cfg, tmp_path)

    # Verify valid JSON on every subcommand
    for argv in (
        ["doctor", "--config", cfg_path, "--json"],
        ["observe", "--config", cfg_path, "--json"],
        ["delta", "--config", cfg_path, "--json"],
        ["baseline", "--config", cfg_path, "--json"],
        ["cadence", "--dry-run", "--config", cfg_path, "--json"],
        ["audit", "hot", "--config", cfg_path, "--json"],
    ):
        capsys.readouterr()
        rc = main(argv)
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert isinstance(parsed, dict)

    # Verify pack --json parses cleanly and enforces REQ-PCK-03 redaction (REQ-IF-03B)
    capsys.readouterr()
    rc_pack = main([
        "pack", "--project", "Demo", "--role", "execution", "--task", "check",
        "--max-admissibility", "internal", "--config", cfg_path, "--json",
    ])
    assert rc_pack == 0
    captured = capsys.readouterr()
    pack_json = json.loads(captured.out)
    assert pack_json["project"] == "Demo"
    assert pack_json["role"] == "execution"
    assert pack_json["excluded_counts"] == {"hot": 2, "cold": 0}
    assert len(pack_json["hot"]) == 1
    assert pack_json["hot"][0]["path"] == "qmd://hot/reference/public-ok.md"

    combined = captured.out + captured.err
    for forbidden in (
        "secret-merger-plan",
        "KB-SECRET-1",
        secret_sha,
        "Restricted snippet",
        "unmapped/ghost",
        "proprietary",
    ):
        assert forbidden not in combined

    # Also verify research role pack --json redacts cold inherited-proprietary hits (REQ-IF-03B)
    cold_root = os.path.join(cfg.held_root, "cold_test")
    os.makedirs(cold_root, exist_ok=True)
    cold_secret = os.path.join(cold_root, "cold-secret-source.md")
    with open(cold_secret, "w", encoding="utf-8") as fh:
        fh.write("Confidential raw terms.\n")
    cold_secret_sha = hashing.sha256_file(cold_secret)
    with open(secret_file, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-SECRET-1\nstatus: seeded\ntype: reference-note\n"
            f"admissibility: proprietary\nsources:\n  - sha256: {cold_secret_sha}\n---\n\n"
            "# Secret Merger\n\n## S\nRestricted snippet.\n"
        )
    cold_hits = json.dumps([
        {"file": "qmd://cold/cold-secret-source.md?index=cold", "score": 0.77},
    ])
    mock_qmd_both = _write_exec(
        tmp_path / "mock_qmd_both",
        (
            "import sys\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--version':\n"
            "    print('qmd 1.0.0')\n"
            "    sys.exit(0)\n"
            "if '--index' in sys.argv:\n"
            f"    print({cold_hits!r})\n"
            "else:\n"
            f"    print({hot_hits!r})\n"
        ),
    )
    cfg_both = cfg.with_overrides(
        qmd=QmdConfig(
            bin=mock_qmd_both,
            cwd=str(tmp_path),
            collection_roots={"hot": cfg.hot_root, "cold": cold_root},
        )
    )
    capsys.readouterr()
    rc_res = main([
        "pack", "--project", "Demo", "--role", "research", "--task", "check",
        "--max-admissibility", "internal", "--config", _write_config(cfg_both, tmp_path), "--json",
    ])
    assert rc_res == 0
    cap_res = capsys.readouterr()
    res_json = json.loads(cap_res.out)
    assert res_json["excluded_counts"] == {"hot": 2, "cold": 1}
    assert res_json["cold"] == []
    for leak in ("cold-secret-source", cold_secret_sha, "Confidential raw terms", "proprietary"):
        assert leak not in (cap_res.out + cap_res.err)


def test_cadence_apply_exits_1_on_promotion_failure_or_reindex_error(tmp_path, synth_corpus):
    # REQ-IF-03A: cadence --apply exits 1 on promotion failure OR reindex error, 0 when clean
    from context_engine.models import QmdConfig

    cfg, _ = synth_corpus
    ok_qmd = _write_exec(tmp_path / "ok_qmd", "print('ok')\n")
    fail_qmd = _write_exec(
        tmp_path / "fail_qmd",
        "import sys\nprint('fail', file=sys.stderr)\nsys.exit(1)\n",
    )

    # 1. Clean corpus + passing reindex -> exit 0
    cfg_ok = cfg.with_overrides(qmd=QmdConfig(bin=ok_qmd, cwd=str(tmp_path)))
    assert main(["cadence", "--apply", "--config", _write_config(cfg_ok, tmp_path)]) == 0

    # 2. Clean corpus + failing reindex -> exit 1
    cfg_fail_idx = cfg.with_overrides(qmd=QmdConfig(bin=fail_qmd, cwd=str(tmp_path)))
    assert main(["cadence", "--apply", "--config", _write_config(cfg_fail_idx, tmp_path)]) == 1

    # 3. Failing inbox artifact + passing reindex -> exit 1
    bad_art = os.path.join(cfg.inbox_dir, "bad.md")
    with open(bad_art, "w", encoding="utf-8") as fh:
        fh.write("---\nid: KB-bad\ntype: reference-note\n---\n\n# Bad\n\n## S\nno sources\n")
    assert main(["cadence", "--apply", "--config", _write_config(cfg_ok, tmp_path)]) == 1


def test_audit_hot_cli_propagates_chunk_and_near_dup_policy(tmp_path, synth_corpus):
    # REQ-GOV-07: cmd_audit passes near_dup_threshold, chunk_max_chars, chunk_max_est_tokens
    cfg, _ = synth_corpus
    ref = os.path.join(cfg.hot_root, "reference")
    os.makedirs(ref, exist_ok=True)
    # Two files with ~0.75 Jaccard similarity and a 2,500-char section
    shared = " ".join(f"tok{i}" for i in range(60))
    body_a = f"## S\n{shared} " + ("a" * 2100) + "\n"
    with open(os.path.join(ref, "topic.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "---\nid: KB-a\nstatus: seeded\ntype: reference-note\n"
            f"sources:\n  - sha256: {'A' * 64}\n---\n\n# Topic\n\n{body_a}"
        )
    # With chunk_max_chars=2400 -> FAIL
    cfg_tight = cfg.with_overrides(chunk_max_chars=2400, chunk_max_est_tokens=600)
    assert main(["audit", "hot", "--config", _write_config(cfg_tight, tmp_path)]) == 1
    # With default 3600 -> PASS
    assert main(["audit", "hot", "--config", _write_config(cfg, tmp_path)]) == 0

    # Add near-dup with ~0.75 similarity: passes at threshold=0.85, fails at threshold=0.60
    other = " ".join(f"tok{i}" for i in range(52)) + " " + " ".join(f"diff{i}" for i in range(12))
    with open(os.path.join(ref, "topic (1).md"), "w", encoding="utf-8") as fh:
        fh.write(
            "---\nid: KB-b\nstatus: seeded\ntype: reference-note\n"
            f"sources:\n  - sha256: {'B' * 64}\n---\n\n# Topic\n\n## S\n{other}\n"
        )
    # Replace topic.md with matching small size for clean Jaccard comparison
    with open(os.path.join(ref, "topic.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "---\nid: KB-a\nstatus: seeded\ntype: reference-note\n"
            f"sources:\n  - sha256: {'A' * 64}\n---\n\n# Topic\n\n## S\n{shared}\n"
        )
    cfg_hi = cfg.with_overrides(near_dup_threshold=0.85)
    assert main(["audit", "hot", "--config", _write_config(cfg_hi, tmp_path)]) == 0
    cfg_lo = cfg.with_overrides(near_dup_threshold=0.60)
    assert main(["audit", "hot", "--config", _write_config(cfg_lo, tmp_path)]) == 1
