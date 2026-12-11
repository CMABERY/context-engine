"""End-to-end cadence pipeline over a tiny SYNTHETIC corpus (no live backend)."""
import os

from context_engine.core import cadence


def _fake_reindex_runner(argv):
    return "reindex ok: " + " ".join(argv)


def _seed_corpus(cfg):
    live = cfg.live_roots[0]
    # near-lossless reference note (chunk-clean, no chat markers)
    with open(os.path.join(live, "note.md"), "w", encoding="utf-8") as fh:
        fh.write("# Topic\n\n## A\nshort body\n\n## B\nmore body\n")
    # aggressive multi-turn chat -> queued for distillation
    with open(os.path.join(live, "chat.md"), "w", encoding="utf-8") as fh:
        fh.write("## Prompt\nq1\n## Response\na1\n## Prompt\nq2\n## Response\na2\n")


def test_cadence_dry_run_detects_without_mutating(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    summary = cadence.run(cfg, apply=False, runner=_fake_reindex_runner)
    assert summary["new"] == 2
    # dry-run does not promote/seed/queue
    assert summary["promoted"] == 0
    # inbox stays empty
    assert os.listdir(cfg.inbox_dir) == ["_queue"] or os.listdir(cfg.inbox_dir) == []


def test_cadence_apply_seeds_promotes_and_queues(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    summary = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)

    assert summary["new"] == 2
    assert summary["seeded"] == 1
    assert summary["queued"] == 1
    assert summary["promoted"] == 1
    assert summary["failures"] == []

    # the near-lossless note was promoted into the reference domain
    promoted = os.path.join(cfg.hot_root, "reference", "note.md")
    assert os.path.exists(promoted)

    # the aggressive chat produced a distill-queue descriptor
    queue_files = os.listdir(cfg.queue_dir)
    assert any(f.endswith(".distill.json") for f in queue_files)

    # reindex ran via the injected runner
    assert "reindex" in summary


def test_cadence_apply_is_idempotent_on_second_run(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    # second run: both files are now seen (promoted source + queued cadence-seen)
    second = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    assert second["new"] == 0
    assert second["promoted"] == 0


def test_same_basename_sources_are_not_dropped(synth_corpus):
    # Two distinct sources sharing a basename must BOTH survive (no silent
    # overwrite in the inbox).
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    os.makedirs(os.path.join(live, "a"))
    os.makedirs(os.path.join(live, "b"))
    with open(os.path.join(live, "a", "note.md"), "w", encoding="utf-8") as fh:
        fh.write("# Note A\n\n## S\nalpha body\n")
    with open(os.path.join(live, "b", "note.md"), "w", encoding="utf-8") as fh:
        fh.write("# Note B\n\n## S\nbeta body\n")

    summary = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    assert summary["new"] == 2
    assert summary["seeded"] == 2
    assert summary["promoted"] == 2          # neither silently dropped
    assert summary["failures"] == []
    ref = os.path.join(cfg.hot_root, "reference")
    md = [f for f in os.listdir(ref) if f.endswith(".md")]
    assert len(md) == 2                       # two distinct hot artifacts


def test_dry_run_does_not_create_configured_index(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    cadence.run(cfg, apply=False, runner=_fake_reindex_runner)
    assert not os.path.exists(cfg.index_db)   # configured index untouched


def test_dry_run_preserves_preexisting_file_at_index_path(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    os.makedirs(os.path.dirname(cfg.index_db), exist_ok=True)
    with open(cfg.index_db, "w", encoding="utf-8") as fh:
        fh.write("not a database")
    cadence.run(cfg, apply=False, runner=_fake_reindex_runner)
    with open(cfg.index_db, encoding="utf-8") as fh:
        assert fh.read() == "not a database"   # dry-run never touched it


def test_detect_readonly_leaves_index_db_absent(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    new = cadence.detect_readonly(cfg)
    assert len(new) == 2
    assert not os.path.exists(cfg.index_db)


def test_exact_duplicate_canonical_is_promoted(synth_corpus):
    # layer0 deletes a byte-identical copy; the surviving canonical must still be
    # curated into hot (the delete must not mark its content as seen).
    cfg, _ = synth_corpus
    live = cfg.live_roots[0]
    body = "# Canon\n\n## S\nshared body\n"
    with open(os.path.join(live, "canon.md"), "w", encoding="utf-8") as fh:
        fh.write(body)
    with open(os.path.join(live, "canon (1).md"), "w", encoding="utf-8") as fh:
        fh.write(body)  # byte-identical copy -> layer0 removes it

    summary = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    assert summary["layer0"]["live_delete"] == 1      # the (1) copy removed
    assert summary["promoted"] == 1                    # canonical still promoted
    assert os.path.exists(os.path.join(cfg.hot_root, "reference", "canon.md"))


def test_baseline_marks_everything_seen(synth_corpus):
    cfg, _ = synth_corpus
    _seed_corpus(cfg)
    result = cadence.baseline(cfg, apply=True)
    assert result["baselined"] == 2
    # after baseline, nothing is new
    assert cadence.detect(cfg) == []


def test_cadence_run_records_near_dup_collision_in_near_dup_skipped(synth_corpus):
    # REQ-SEC-02: cadence.dedup_hot + cadence.run near_dup_skipped surface
    from context_engine.utils import hashing

    cfg, _ = synth_corpus
    cfg = cfg.with_overrides(near_dup_threshold=0.5)
    ref = os.path.join(cfg.hot_root, "reference")
    os.makedirs(ref, exist_ok=True)
    common = " ".join(f"word{i}" for i in range(60))
    # Established hot artifact
    with open(os.path.join(ref, "spec.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# Spec\n\n## S\n{common} established.\n")

    # New live source with near-identical text that will be seeded+promoted as spec (1).md
    live = cfg.live_roots[0]
    new_src = os.path.join(live, "spec (1).md")
    with open(new_src, "w", encoding="utf-8") as fh:
        fh.write(f"# Spec\n\n## S\n{common} incoming.\n")

    # First run: pre-occupy near_dup_cold/reference/spec (1).md so move disambiguates to -<sha8>
    cold_ref = os.path.join(cfg.near_dup_cold, "reference")
    os.makedirs(cold_ref, exist_ok=True)
    existing_cold = os.path.join(cold_ref, "spec (1).md")
    with open(existing_cold, "w", encoding="utf-8") as fh:
        fh.write("KEEP ME\n")

    summary1 = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    assert summary1["promoted"] == 1
    assert summary1["near_dup_moves"] == 1
    assert summary1["near_dup_skipped"] == []
    with open(existing_cold, encoding="utf-8") as fh:
        assert fh.read() == "KEEP ME\n"
    suffixed = [
        f for f in os.listdir(cold_ref)
        if f.startswith("spec (1)-") and f.endswith(".md")
    ]
    assert len(suffixed) == 1

    # Second cadence.run: stage an inbox artifact whose promoted bytes hash to an
    # already-occupied suffixed cold path -> cadence.run records near_dup_skipped!
    src2 = os.path.join(live, "spec (2).md")
    with open(src2, "w", encoding="utf-8") as fh:
        fh.write(f"# Spec\n\n## S\n{common} second incoming.\n")
    sha2 = hashing.sha256_file(src2)
    os.makedirs(cfg.inbox_dir, exist_ok=True)
    inbox_art = os.path.join(cfg.inbox_dir, "spec (2).md")
    with open(inbox_art, "w", encoding="utf-8") as fh:
        fh.write(
            f"---\nid: KB-spec2\ntype: reference-note\nstatus: seeded\n"
            f"sources:\n  - sha256: {sha2}\n    path: {src2}\n---\n\n"
            f"# Spec\n\n## S\n{common} second incoming.\n"
        )
    art2_sha8 = hashing.sha256_file(inbox_art)[:8].lower()
    # Pre-occupy BOTH base and suffixed cold destinations for spec (2).md
    base_cold2 = os.path.join(cold_ref, "spec (2).md")
    suff_cold2 = os.path.join(cold_ref, f"spec (2)-{art2_sha8}.md")
    with open(base_cold2, "w", encoding="utf-8") as fh:
        fh.write("KEEP BASE 2\n")
    with open(suff_cold2, "w", encoding="utf-8") as fh:
        fh.write("KEEP SUFFIX 2\n")
    # Mark src2 seen via baseline so cadence promotes the staged inbox_art directly
    cadence.baseline(cfg, apply=True)
    summary2 = cadence.run(cfg, apply=True, runner=_fake_reindex_runner)
    assert summary2["promoted"] == 1
    assert summary2["near_dup_moves"] == 0
    promoted_hot2 = os.path.abspath(os.path.join(ref, "spec (2).md"))
    assert os.path.exists(promoted_hot2)
    assert {"src": promoted_hot2, "reason": "collision"} in summary2["near_dup_skipped"]
    with open(base_cold2, encoding="utf-8") as fh:
        assert fh.read() == "KEEP BASE 2\n"
    with open(suff_cold2, encoding="utf-8") as fh:
        assert fh.read() == "KEEP SUFFIX 2\n"
