"""Tests for exclusive corpus locking on mutating cadence runs (REQ-REL-02A)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from context_engine import config
from context_engine.cli import main
from context_engine.core import cadence
from context_engine.utils.locks import CorpusLock, CorpusLockError, lock_path_for


def test_req_rel_02a_concurrent_cadence_apply_blocked_with_zero_writes(
    tmp_path, synth_corpus, capsys
):
    cfg, _ = synth_corpus
    assert cfg.manifests_dir and cfg.org_root and cfg.live_roots
    live = Path(cfg.live_roots[0])
    (live / "note.md").write_text("# Note\n\n## S\nBody text.\n", encoding="utf-8")

    cfg_path = tmp_path / "context-engine.yml"
    cfg_path.write_text(config.dump_config(cfg), encoding="utf-8")

    lock_file = lock_path_for(cfg.manifests_dir, cfg.org_root)

    # First run holds the exclusive corpus lock
    with CorpusLock(lock_file):
        before_manifests = sorted(os.listdir(cfg.manifests_dir))
        before_hot = sorted(os.listdir(cfg.hot_root))

        # 1. Direct library cadence.run(apply=True) raises CorpusLockError, zero writes
        with pytest.raises(CorpusLockError, match="lock"):
            cadence.run(cfg, apply=True, runner=lambda _a: "ok")

        # 2. CLI cadence --apply exits non-zero with lock-held error, zero writes
        rc = main(["cadence", "--apply", "--config", str(cfg_path)])
        err = capsys.readouterr().err
        assert rc == 1
        assert "lock" in err.lower()

        # 3. CLI baseline --apply is also serialized
        rc_base = main(["baseline", "--apply", "--config", str(cfg_path)])
        assert rc_base == 1

        # 4. Dry-run cadence still succeeds (never acquires lock)
        rc_dry = main(["cadence", "--dry-run", "--config", str(cfg_path)])
        assert rc_dry == 0

        assert sorted(os.listdir(cfg.manifests_dir)) == before_manifests
        assert sorted(os.listdir(cfg.hot_root)) == before_hot

    # Once released, cadence.run(apply=True) succeeds normally
    summary = cadence.run(cfg, apply=True, runner=lambda _a: "ok")
    assert summary["promoted"] == 1


def test_req_rel_02a_cross_process_cadence_apply_blocked(tmp_path, synth_corpus):
    # Verify OS-level lock contention across separate Python subprocesses
    import subprocess
    import sys

    cfg, _ = synth_corpus
    assert cfg.manifests_dir and cfg.org_root and cfg.live_roots
    live = Path(cfg.live_roots[0])
    (live / "doc.md").write_text("# Doc\n\n## S\nBody.\n", encoding="utf-8")

    cfg_path = tmp_path / "context-engine.yml"
    cfg_path.write_text(config.dump_config(cfg), encoding="utf-8")
    lock_file = lock_path_for(cfg.manifests_dir, cfg.org_root)

    with CorpusLock(lock_file):
        before = sorted(os.listdir(cfg.manifests_dir))
        proc = subprocess.run(
            [sys.executable, "-m", "context_engine.cli", "cadence", "--apply",
             "--config", str(cfg_path)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "lock" in proc.stderr.lower()
        assert sorted(os.listdir(cfg.manifests_dir)) == before
