import pytest

from context_engine.core import provenance
from context_engine.utils import hashing, manifests


def test_tier_for_rules():
    rules = [("/corpus/_hot/", "hot"), ("/corpus/_held/", "cold")]
    assert provenance.tier_for("C:\\corpus\\_hot\\a.md", rules) == "hot"
    assert provenance.tier_for("/mnt/c/corpus/_held/b.md", rules) == "cold"
    assert provenance.tier_for("/mnt/c/corpus/live/c.md", rules) == "live"
    assert provenance.tier_for("anything", None) == "live"


def test_build_and_resolve(tmp_path):
    # A real file the manifest will point at (so current=1).
    src = tmp_path / "live" / "a.md"
    src.parent.mkdir()
    src.write_text("content", encoding="utf-8")
    sha = hashing.sha256_file(str(src))

    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(mp, op="seed", src_abs=str(src), dst_abs=str(src),
                     sha256=sha, size_bytes=src.stat().st_size, reason="r",
                     stage="s")

    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db, [(str(tmp_path / "live"), "live")])

    rec = provenance.resolve(db, sha)
    assert rec["sha256"] == sha.upper()
    assert rec["current"] is True
    assert rec["tier"] == "live"
    assert any("a.md" in p for p in rec["paths"])

    # case-insensitive sha lookup
    assert provenance.resolve(db, sha.lower())["current"] is True


def test_resolve_unknown_sha(tmp_path):
    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir()
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)
    rec = provenance.resolve(db, "DEADBEEF")
    assert rec["paths"] == []
    assert rec["current"] is False


def test_dangling_report(tmp_path):
    present = tmp_path / "here.md"
    present.write_text("x", encoding="utf-8")
    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir()
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)
    report = provenance.dangling_report(db, [str(present), str(tmp_path / "gone.md")])
    by_path = {r["path"]: r for r in report}
    assert by_path[str(present)]["dangling"] is False
    assert by_path[str(tmp_path / "gone.md")]["dangling"] is True


def test_resolve_prefers_current_record(tmp_path):
    # Two manifest records for the SAME sha: one dst is an existing file (current),
    # one dst is a missing path. Names are chosen so plain alphabetical order would
    # pick the missing one -- this pins the 'current DESC' part of the ORDER BY.
    existing = tmp_path / "live" / "z_current.md"
    existing.parent.mkdir()
    existing.write_text("x", encoding="utf-8")
    missing = tmp_path / "live" / "a_missing.md"  # never created on disk

    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    sha = hashing.sha256_file(str(existing))
    manifests.append(mp, op="move", src_abs=None, dst_abs=str(existing),
                     sha256=sha, size_bytes=1, reason="r", stage="s")
    manifests.append(mp, op="move", src_abs=None, dst_abs=str(missing),
                     sha256=sha, size_bytes=1, reason="r", stage="s")

    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db, [(str(tmp_path / "live"), "live")])
    rec = provenance.resolve(db, sha)
    # current record wins despite "a_missing" sorting before "z_current"
    assert rec["current"] is True
    assert rec["path"].endswith("z_current.md")
    assert rec["paths"][0].endswith("z_current.md")


def test_build_refuses_to_clobber_non_sqlite_file(tmp_path):
    # If index_db is misconfigured to point at a real file, build must refuse
    # rather than destroy it.
    manifests_dir = tmp_path / "_prov"
    manifests_dir.mkdir()
    db = tmp_path / "precious.txt"
    db.write_text("do not delete me", encoding="utf-8")
    with pytest.raises(ValueError):
        provenance.build(str(manifests_dir), str(db))
    assert db.read_text(encoding="utf-8") == "do not delete me"


def test_build_replaces_existing_index_atomically(tmp_path):
    src = tmp_path / "live" / "a.md"
    src.parent.mkdir()
    src.write_text("x", encoding="utf-8")
    sha = hashing.sha256_file(str(src))
    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(mp, op="seed", src_abs=str(src), dst_abs=str(src),
                     sha256=sha, size_bytes=1, reason="r", stage="s")
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)   # first build
    provenance.build(str(manifests_dir), db)   # rebuild over an existing index
    assert provenance.resolve(db, sha)["current"] is True


def test_dangling_report_recoverable_by_name(tmp_path):
    # A current INDEX record shares the basename of a now-missing artifact path:
    # the file moved/was relocated, so it is recoverable, not dangling.
    present = tmp_path / "hot" / "doc.md"
    present.parent.mkdir()
    present.write_text("x", encoding="utf-8")
    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(mp, op="promote", src_abs=None, dst_abs=str(present),
                     sha256=hashing.sha256_file(str(present)), size_bytes=1, reason="r", stage="s")
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)

    missing_other = str(tmp_path / "elsewhere" / "doc.md")  # shares basename
    r = provenance.dangling_report(db, [missing_other])[0]
    assert r["exists"] is False
    assert r["recoverable_by_name"] is True
    assert r["dangling"] is False


def test_build_cleans_up_temp_file_and_preserves_prior_index_on_exception(
    tmp_path, monkeypatch
):
    # REQ-REL-01: mid-build exception leaves 0 temp files and prior index intact
    import os

    src = tmp_path / "live" / "a.md"
    src.parent.mkdir()
    src.write_text("prior content", encoding="utf-8")
    sha = hashing.sha256_file(str(src))
    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(
        mp, op="seed", src_abs=str(src), dst_abs=str(src),
        sha256=sha, size_bytes=src.stat().st_size, reason="r", stage="s",
    )
    idx_dir = tmp_path / "_idx"
    idx_dir.mkdir()
    db = str(idx_dir / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db)
    prior_bytes = (idx_dir / "INDEX.sqlite").read_bytes()

    def boom_replace(_src, _dst):
        raise RuntimeError("injected mid-build failure")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(RuntimeError, match="injected mid-build failure"):
        provenance.build(str(manifests_dir), db)

    # 0 temp files left behind and prior index byte-identical + readable
    assert sorted(os.listdir(idx_dir)) == ["INDEX.sqlite"]
    assert (idx_dir / "INDEX.sqlite").read_bytes() == prior_bytes
    assert provenance.resolve(db, sha)["current"] is True


def test_req_prv_03a_modified_file_marks_old_digest_not_current(tmp_path):
    # REQ-PRV-03A: modifying a previously logged file on disk and rebuilding
    # the provenance index marks the old digest row current=False.
    src = tmp_path / "live" / "doc.md"
    src.parent.mkdir()
    src.write_text("version 1\n", encoding="utf-8")
    old_sha = hashing.sha256_file(str(src))

    manifests_dir = tmp_path / "_prov"
    mp = str(manifests_dir / "m.jsonl")
    manifests.append(
        mp, op="seed", src_abs=str(src), dst_abs=str(src),
        sha256=old_sha, size_bytes=src.stat().st_size, reason="v1", stage="s",
    )
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(manifests_dir), db, [(str(tmp_path / "live"), "live")])
    assert provenance.resolve(db, old_sha)["current"] is True

    # Overwrite the same path on disk with different bytes and rebuild
    src.write_text("version 2 mutated\n", encoding="utf-8")
    new_sha = hashing.sha256_file(str(src))
    assert new_sha != old_sha
    provenance.build(str(manifests_dir), db, [(str(tmp_path / "live"), "live")])

    rec_old = provenance.resolve(db, old_sha)
    assert rec_old["current"] is False
    assert any("doc.md" in p for p in rec_old["paths"])


def test_resolve_nonexistent_db_creates_zero_files(tmp_path):
    missing_db = tmp_path / "never_created.sqlite"
    rec = provenance.resolve(str(missing_db), "A" * 64)
    assert rec["current"] is False
    assert rec["paths"] == []
    assert not missing_db.exists()


def test_provenance_concurrent_readers_during_build(tmp_path):
    # REQ-REL-02: concurrent resolve() readers survive provenance.build() with zero errors
    # on both POSIX and Windows NTFS.
    import threading

    from context_engine.utils import hashing, manifests

    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir()
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    doc = live_dir / "doc.md"
    doc.write_text("# Concurrent provenance\n", encoding="utf-8")
    sha = hashing.sha256_file(str(doc))
    manifests.append(
        str(manifests_dir / "m.jsonl"),
        op="baseline",
        src_abs=None,
        dst_abs=str(doc),
        sha256=sha,
        size_bytes=doc.stat().st_size,
        reason="seed",
        stage="test",
        reversible=True,
    )
    db = str(tmp_path / "INDEX.sqlite")
    rules = [(str(live_dir), "live")]
    provenance.build(str(manifests_dir), db, rules)

    stop = threading.Event()
    errors: list[BaseException] = []
    reads = 0
    lock = threading.Lock()

    def _reader() -> None:
        nonlocal reads
        while not stop.is_set():
            try:
                rec = provenance.resolve(db, sha)
                if not rec["current"]:
                    errors.append(RuntimeError(f"expected current=True, got {rec}"))
                    return
                with lock:
                    reads += 1
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                return

    threads = [threading.Thread(target=_reader) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for _ in range(5):
            provenance.build(str(manifests_dir), db, rules)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)

    assert errors == []
    assert reads > 0
