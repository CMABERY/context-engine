from context_engine.core import normalize


def test_apply_id_convention_adds_prefix_and_maps_status():
    fm = normalize.apply_id_convention({"status": "active"}, "my-slug")
    assert fm["id"] == "KB-my-slug"
    assert fm["status"] == "reviewed"   # active -> reviewed
    assert fm["distill"] == 3           # default


def test_apply_id_convention_custom_prefix_keeps_existing_prefixed_id():
    fm = normalize.apply_id_convention({"id": "ACME-keep"}, "slug", id_prefix="ACME-")
    assert fm["id"] == "ACME-keep"


def test_apply_id_convention_unknown_status_defaults():
    fm = normalize.apply_id_convention({"status": "weird"}, "s")
    assert fm["status"] == "seeded"


def test_repair_encoding_fixes_latin1_and_cp1252_mojibake():
    bad_latin1 = "em\xe2\x80\x94dash"
    assert normalize.repair_encoding(bad_latin1) == "em—dash"
    # Windows-1252 (cp1252) misread UTF-8 punctuation
    sample = "em—dash, en–dash, ‘left’ “double”… • →"
    bad_cp1252 = sample.encode("utf-8").decode("cp1252", errors="replace")
    repaired = normalize.repair_encoding(bad_cp1252)
    assert repaired == sample
    # idempotent
    assert normalize.repair_encoding(repaired) == sample


def test_normalize_file_reemits_frontmatter():
    text = "---\nstatus: active\n---\n\n# Title\n\nbody\n"
    out = normalize.normalize_file(text, "title", None, None)
    assert out.startswith("---\n")
    assert "id: KB-title" in out
    assert "status: reviewed" in out
    assert "# Title" in out


def test_normalize_file_no_frontmatter_passthrough():
    text = "# Just a title\n\nno frontmatter\n"
    assert normalize.normalize_file(text, "x", None, None) == text


def test_run_changes_files_and_logs_honest_reversibility_and_hashes(tmp_path):
    # REQ-REL-03 & REQ-REL-03A: in-place rewrite without backup logs reversible=False
    # and records both old_sha256 and new_sha256
    import json

    from context_engine.utils import hashing

    hot = tmp_path / "_hot"
    hot.mkdir()
    target = hot / "a.md"
    target.write_text("---\nstatus: active\n---\n\n# A\n\nbody\n", encoding="utf-8")
    old_sha = hashing.sha256_file(str(target))
    mp = str(tmp_path / "m.jsonl")
    plan = normalize.run(str(hot), None, mp, apply=True)
    assert any(p["changed"] for p in plan)
    content = target.read_text(encoding="utf-8")
    assert "status: reviewed" in content
    new_sha = hashing.sha256_file(str(target))

    rows = [json.loads(line) for line in open(mp, encoding="utf-8") if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["op"] == "normalize"
    assert row["reversible"] is False
    assert row["old_sha256"] == old_sha
    assert row["new_sha256"] == new_sha
    assert row["sha256"] == new_sha


def test_run_with_backup_dir_logs_reversible_true_and_preserves_prior_bytes(tmp_path):
    # REQ-REL-03 & REQ-REL-03A: with backup_dir, prior bytes are recoverable -> reversible=True
    import json

    from context_engine.utils import hashing

    hot = tmp_path / "_hot"
    backup = tmp_path / "_cold" / "normalize-backups"
    hot.mkdir()
    target = hot / "b.md"
    original_bytes = b"---\r\nstatus: active\r\n---\r\n\r\n# B\r\n\r\nbody\r\n"
    target.write_bytes(original_bytes)
    old_sha = hashing.sha256_bytes(original_bytes)
    mp = str(tmp_path / "m_bak.jsonl")
    plan = normalize.run(str(hot), None, mp, apply=True, backup_dir=str(backup))
    assert plan[0]["changed"] is True
    rows = [json.loads(line) for line in open(mp, encoding="utf-8") if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["reversible"] is True
    assert row["old_sha256"] == old_sha
    assert row["new_sha256"] == hashing.sha256_file(str(target))
    assert row["backup_abs"]
    assert hashing.sha256_file(row["backup_abs"]) == old_sha
