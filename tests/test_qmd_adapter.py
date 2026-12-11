"""qmd adapter — command construction + recall behaviour with an injected runner.

Adapted from corpus-free fixtures: all paths here are synthetic placeholders.
"""
from context_engine.adapters import qmd
from context_engine.models import QmdConfig

CFG = QmdConfig()

HOT_STRONG = "result: hot/reference/x.md  score: 0.81\nresult: hot/reference/y.md  score: 0.55\n"
HOT_WEAK = "result: hot/reference/x.md  score: 0.12\n"
HOT_MISS = "No results found.\n"
COLD_HIT = "result: cold/held/bar.md  score: 0.72\n"


# --- command construction -------------------------------------------------

def test_hot_command_shape():
    cmd = qmd.hot_command("my query", CFG)
    assert cmd[0] == "query"
    assert "--json" in cmd
    assert "--index" not in cmd
    # RAW query as a single argv element (no literal surrounding quotes).
    assert cmd[-1] == "my query"


def test_cold_command_uses_search_and_index():
    cmd = qmd.cold_command("my query", CFG)
    assert cmd[0] == "search"
    assert "query" not in cmd
    assert "--index" in cmd
    assert "cold" in cmd


def test_cold_command_respects_custom_index():
    cmd = qmd.cold_command("q", QmdConfig(cold_index="archive"))
    assert "archive" in cmd


def test_raw_query_not_pre_quoted():
    # The query must reach argv verbatim; quoting is the runner's responsibility,
    # so direct subprocess mode does not receive literal quote characters.
    assert qmd.hot_command('say "hi"', CFG)[-1] == 'say "hi"'
    assert qmd.cold_command('a b', CFG)[-1] == "a b"


def test_build_shell_command_quotes_components():
    import shlex
    cfg = QmdConfig(bin="qmd", cwd="/my dir")
    cmd = qmd.build_shell_command(cfg, qmd.hot_command('say "hi" now', cfg))
    parts = shlex.split(cmd)  # bash would parse it the same way
    assert parts[0] == "cd"
    assert "/my dir" in parts          # cwd round-trips intact despite the space
    assert parts[-1] == 'say "hi" now'  # query round-trips intact, quotes preserved
    assert "query" in parts and "--json" in parts


def test_reindex_commands():
    commands, labels = qmd.reindex_commands(CFG)
    assert commands == [["update"], ["embed", "-c", "hot"], ["status"]]
    assert labels == ["update", "embed", "status"]
    # honors hot_collection
    cmds2, _ = qmd.reindex_commands(QmdConfig(hot_collection="primary"))
    assert ["embed", "-c", "primary"] in cmds2


# --- parsing --------------------------------------------------------------

def test_parse_results_text_and_miss():
    assert qmd.parse_results(HOT_STRONG)[0]["score"] == 0.81
    assert qmd.parse_results(HOT_MISS) == []


def test_parse_results_json_with_noise():
    raw = 'Reranking...\n[{"score": 0.9, "file": "qmd://hot/a.md"}]\n'
    out = qmd.parse_results(raw)
    assert out[0]["score"] == 0.9
    assert out[0]["path"].endswith("a.md")


def test_should_fallback():
    assert qmd.should_fallback(HOT_MISS) is True
    assert qmd.should_fallback(HOT_WEAK) is True
    assert qmd.should_fallback(HOT_STRONG) is False


# --- recall (both tiers always run) --------------------------------------

def test_recall_runs_both_tiers():
    calls = []

    def fake_runner(args):
        calls.append(args)
        return COLD_HIT if ("--index" in args) else HOT_STRONG

    out = qmd.recall("q", qmd=CFG, runner=fake_runner)
    hot_calls = [c for c in calls if "query" in c and "--index" not in c]
    cold_calls = [c for c in calls if "--index" in c]
    assert len(hot_calls) == 1 and len(cold_calls) == 1
    assert out["hot"][0]["score"] == 0.81
    assert out["cold"][0]["path"].endswith("bar.md")
    assert out["tiers"] == ["hot", "cold"]
    assert out["weak_hot"] is False


def test_recall_dedup_and_cap():
    hot = [{"path": "qmd://hot/x.md", "score": 0.8}]
    cold = [{"path": "qmd://hot/x.md?index=cold", "score": 0.7},
            {"path": "qmd://cold/u.md?index=cold", "score": 0.6}]
    deduped = qmd._dedup_cold(hot, cold)
    assert not any("x.md" in r["path"] for r in deduped)
    assert any("u.md" in r["path"] for r in deduped)


def test_recall_weak_hot_flag():
    def fake_runner(args):
        return COLD_HIT if "--index" in args else HOT_WEAK
    out = qmd.recall("q", qmd=CFG, runner=fake_runner)
    assert out["weak_hot"] is True
    assert len(out["cold"]) > 0  # cold still surfaced


def test_recall_include_cold_false_makes_zero_cold_calls():
    # REQ-PCK-04
    calls = []

    def fake_runner(args):
        calls.append(args)
        return COLD_HIT if "--index" in args else HOT_STRONG

    out = qmd.recall("q", qmd=CFG, runner=fake_runner, include_cold=False)
    assert len(calls) == 1
    assert "--index" not in calls[0]
    assert out["cold"] == []
    assert out["tiers"] == ["hot"]


# --- probe ----------------------------------------------------------------

def test_probe_available():
    out = qmd.probe(qmd=CFG, runner=lambda a: "qmd 1.4.2")
    assert out["available"] is True


def test_probe_unavailable_on_error():
    def boom(args):
        raise OSError("not found")
    out = qmd.probe(qmd=CFG, runner=boom)
    assert out["available"] is False


# --- REQ-RET-07B: explicit `--` option terminator --------------------------

def test_commands_insert_double_dash_before_leading_dash_query():
    hot_argv = qmd.hot_command("--index evil", CFG)
    assert hot_argv == ["query", "--json", "--", "--index evil"]
    cold_argv = qmd.cold_command("--index evil", CFG)
    assert cold_argv == ["search", "--json", "--index", "cold", "--", "--index evil"]


# --- login_shell ~ expansion & quoting -------------------------------------

def test_build_shell_command_expands_tilde_safely():
    cfg = QmdConfig(bin="~/my bin/qmd", cwd="~/work dir", login_shell=True)
    cmd = qmd.build_shell_command(cfg, ["query", "--json", "--", "--index evil; rm -rf /"])
    assert cmd.startswith('cd "$HOME"/')
    assert '"$HOME"/' in cmd
    assert "'--index evil; rm -rf /'" in cmd


def _write_exec_script(path, body: str) -> str:
    import stat

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _write_py_cli(path, py_body: str) -> str:
    """Write a cross-platform executable mock CLI (shebang on POSIX, .cmd wrapper on Windows)."""
    import stat
    import sys

    path.parent.mkdir(parents=True, exist_ok=True)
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


def test_make_runner_login_shell_expands_tilde_end_to_end(tmp_path, monkeypatch):
    # Live POSIX bash -lc check that ~ in both cwd and bin resolves against $HOME
    import sys

    import pytest

    if sys.platform == "win32":
        pytest.skip("login_shell=True uses POSIX bash -lc with POSIX $HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "work dir"
    work.mkdir()
    script = _write_exec_script(
        tmp_path / "bin" / "fake_qmd",
        "#!/usr/bin/env bash\npwd\nprintf '%s\\n' \"$@\"\n",
    )
    assert script
    cfg = QmdConfig(bin="~/bin/fake_qmd", cwd="~/work dir", login_shell=True)
    out = qmd.make_runner(cfg)(["--version"])
    lines = out.strip().splitlines()
    assert lines[0] == str(work)
    assert lines[1] == "--version"


# --- REQ-RET-07: non-zero subprocess exit codes ----------------------------

def test_make_runner_probe_recall_reindex_fail_on_nonzero_exit(tmp_path):
    import pytest

    script = _write_py_cli(
        tmp_path / "fail_qmd",
        (
            "import sys\n"
            "print('qmd 9.9.9')\n"
            "print('boom on stderr', file=sys.stderr)\n"
            "sys.exit(1)\n"
        ),
    )
    cfg = QmdConfig(bin=script, cwd=str(tmp_path))

    # Direct make_runner raises QmdError carrying exit code
    with pytest.raises(qmd.QmdError) as exc_info:
        qmd.make_runner(cfg)(["--version"])
    assert exc_info.value.returncode == 1
    assert exc_info.value.timed_out is False

    # probe reports available=False despite non-empty stdout
    pr = qmd.probe(qmd=cfg)
    assert pr["available"] is False
    assert pr["returncode"] == 1

    # recall reports backend failure
    rec = qmd.recall("hello", qmd=cfg)
    assert rec["ok"] is False
    assert rec["hot"] == []
    assert rec["error"] is not None
    assert rec["error"]["returncode"] == 1

    # reindex reports backend failure
    rx = qmd.reindex(qmd=cfg, apply=True)
    assert rx["ok"] is False
    assert rx["returncode"] == 1
    assert rx["error"]


# --- REQ-RET-07A: strict stdout / stderr separation ------------------------

def test_make_runner_separates_stdout_json_from_bracketed_stderr(tmp_path):
    script = _write_py_cli(
        tmp_path / "noisy_qmd",
        (
            "import sys\n"
            "print('[INFO] loading model [v2]', file=sys.stderr)\n"
            "print('[{\"file\": \"qmd://hot/a.md\", \"score\": 0.88}]')\n"
            "print('[INFO] done [ok]', file=sys.stderr)\n"
        ),
    )
    cfg = QmdConfig(bin=script, cwd=str(tmp_path))
    raw_stdout = qmd.make_runner(cfg)(qmd.hot_command("test", cfg))
    assert "[INFO]" not in raw_stdout
    rec = qmd.recall("test", qmd=cfg, include_cold=False)
    assert rec["ok"] is True
    assert len(rec["hot"]) == 1
    assert rec["hot"][0]["path"] == "qmd://hot/a.md"
    assert rec["hot"][0]["score"] == 0.88


# --- REQ-PRF-04 / TBR-2: configurable subprocess timeout -------------------

def test_default_timeout_is_60s_and_timeout_returns_structured_error(tmp_path):
    import time

    import pytest

    assert QmdConfig().timeout_seconds == 60.0

    sleeper = _write_py_cli(
        tmp_path / "slow_qmd",
        "import time\ntime.sleep(5)\n",
    )
    cfg = QmdConfig(bin=sleeper, cwd=str(tmp_path), timeout_seconds=0.2)

    t0 = time.monotonic()
    with pytest.raises(qmd.QmdError) as exc_info:
        qmd.make_runner(cfg)(["--version"])
    elapsed = time.monotonic() - t0
    assert elapsed <= 1.0
    assert exc_info.value.timed_out is True

    t1 = time.monotonic()
    rec = qmd.recall("q", qmd=cfg)
    assert (time.monotonic() - t1) <= 1.0
    assert rec["ok"] is False
    assert rec["timed_out"] is True
    assert rec["error"]["code"] == "timeout"

    pr = qmd.probe(qmd=cfg)
    assert pr["available"] is False
    assert pr["timed_out"] is True

    rx = qmd.reindex(qmd=cfg, apply=True)
    assert rx["ok"] is False
    assert rx["timed_out"] is True
    assert rx["code"] == "timeout"
