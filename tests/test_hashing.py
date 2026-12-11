import hashlib

from context_engine.utils import hashing


def test_sha256_file_is_uppercase_hex(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes(b"hello world")
    digest = hashing.sha256_file(str(p))
    assert digest == hashlib.sha256(b"hello world").hexdigest().upper()
    assert digest == digest.upper()
    assert len(digest) == 64


def test_sha256_text_and_bytes_agree():
    assert hashing.sha256_text("abc") == hashing.sha256_bytes(b"abc")


def test_sha256_bytes_matches_external_vector():
    # Pin to an independent hashlib vector so a wrong digest (e.g. MD5) is caught,
    # not just internal self-consistency.
    assert hashing.sha256_bytes(b"abc") == hashlib.sha256(b"abc").hexdigest().upper()


def test_sha256_text_locks_utf8_contract():
    # Non-ASCII input pins the UTF-8 encoding contract of sha256_text.
    assert hashing.sha256_text("café") == \
        hashlib.sha256("café".encode("utf-8")).hexdigest().upper()


def test_scan_groups_duplicates(tmp_path):
    (tmp_path / "a.md").write_text("same", encoding="utf-8")
    (tmp_path / "b.md").write_text("same", encoding="utf-8")
    (tmp_path / "c.md").write_text("different", encoding="utf-8")
    buckets = hashing.scan(str(tmp_path))
    dup_groups = [paths for paths in buckets.values() if len(paths) > 1]
    assert len(dup_groups) == 1
    assert len(dup_groups[0]) == 2


def test_scan_respects_exclude_globs(tmp_path):
    (tmp_path / "keep.md").write_text("x", encoding="utf-8")
    skip_dir = tmp_path / ".venv"
    skip_dir.mkdir()
    (skip_dir / "lib.py").write_text("y", encoding="utf-8")
    buckets = hashing.scan(str(tmp_path), ["**/.venv/**"])
    all_paths = [p for ps in buckets.values() for p in ps]
    assert any("keep.md" in p for p in all_paths)
    assert not any(".venv" in p for p in all_paths)


def test_scan_prunes_excluded_dirs_and_filters_extensions_before_hashing(
    tmp_path, monkeypatch
):
    # REQ-PRF-03 & REQ-PRF-03A: excluded dirs are pruned before descending and
    # non-matching extensions are never hashed.
    (tmp_path / "keep.md").write_text("hello md", encoding="utf-8")
    (tmp_path / "big.bin").write_bytes(b"\x00" * 65536)

    # Excluded directories containing 100 files each
    for skip_name in (".git", ".venv", "node_modules", "__pycache__", "_provenance", "ignored_dir"):
        d = tmp_path / skip_name
        d.mkdir()
        for i in range(20):
            (d / f"f{i}.md").write_text(f"ignored {i}", encoding="utf-8")

    hashed: list[str] = []
    real_sha = hashing.sha256_file

    def spy_sha(path: str) -> str:
        hashed.append(path)
        return real_sha(path)

    visited_dirs: list[str] = []
    import os

    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(dirpath)
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(hashing, "sha256_file", spy_sha)
    monkeypatch.setattr(os, "walk", spy_walk)

    buckets = hashing.scan(
        str(tmp_path),
        exclude_globs=["**/ignored_dir/**"],
        extensions=(".md",),
    )
    all_paths = [p for ps in buckets.values() for p in ps]
    assert all_paths == [str(tmp_path / "keep.md")]
    assert hashed == [str(tmp_path / "keep.md")]
    # Zero excluded directories descended into
    assert visited_dirs == [str(tmp_path)]


def test_layer0_and_delta_prune_excluded_dirs_and_skip_bin_hashing(tmp_path, monkeypatch):
    # REQ-PRF-03 & REQ-PRF-03A end-to-end on layer0 and delta
    from context_engine.core import delta, layer0

    org = tmp_path / "_org"
    live = org / "live"
    held = org / "_held"
    hot = org / "_hot"
    for d in (live, held, hot):
        d.mkdir(parents=True)

    (live / "doc.md").write_text("# Doc\nbody\n", encoding="utf-8")
    (live / "blob.bin").write_bytes(b"\xff" * 65536)
    excluded = live / "vendor_skip"
    excluded.mkdir()
    for i in range(100):
        (excluded / f"x{i}.md").write_text(f"skip {i}\n", encoding="utf-8")

    hashed_paths: list[str] = []
    real_sha = hashing.sha256_file

    def spy_sha(path: str) -> str:
        hashed_paths.append(path)
        return real_sha(path)

    monkeypatch.setattr(hashing, "sha256_file", spy_sha)
    monkeypatch.setattr(delta, "sha256_file", spy_sha)

    layer0.run(
        org_root=str(org),
        live_roots=[str(live)],
        held_root=str(held),
        superseded_root=str(held / "superseded"),
        manifest_path=str(tmp_path / "m.jsonl"),
        apply=False,
        exclude_globs=["**/vendor_skip/**"],
    )
    assert not any("blob.bin" in p for p in hashed_paths)
    assert not any("vendor_skip" in p for p in hashed_paths)

    hashed_paths.clear()
    found = delta.new_files(
        [str(live)],
        str(tmp_path / "absent.sqlite"),
        str(hot),
        exclude_globs=["**/vendor_skip/**"],
        org_root=str(org),
    )
    assert [f["path"] for f in found] == [str(live / "doc.md")]
    assert hashed_paths == [str(live / "doc.md")]
