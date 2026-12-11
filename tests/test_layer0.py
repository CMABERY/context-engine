import json
import os

import pytest

from context_engine.core import layer0, provenance
from context_engine.utils import hashing


def _build_tree(tmp_path):
    org = tmp_path / "org"
    live = org / "live"
    held = org / "_held"
    live.mkdir(parents=True)
    held.mkdir(parents=True)
    # byte-identical accidental copy -> delete the (1)
    (live / "base.md").write_text("v1", encoding="utf-8")
    (live / "base (1).md").write_text("v1", encoding="utf-8")
    # true revision lineage -> move the (1) cold
    (live / "rev.md").write_text("AAA", encoding="utf-8")
    (live / "rev (1).md").write_text("BBB", encoding="utf-8")
    return org, live, held


def _read_manifest(mp: str) -> list[dict]:
    if not os.path.exists(mp):
        return []
    with open(mp, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_layer0_dry_run_plan(tmp_path):
    org, live, held = _build_tree(tmp_path)
    plan = layer0.run(org_root=str(org), live_roots=[str(live)],
                      held_root=str(held),
                      superseded_root=str(held / "superseded"),
                      manifest_path=str(tmp_path / "m.jsonl"), apply=False)
    assert plan["live_delete"] == 1
    assert plan["lineage_move"] == 1
    assert plan["skipped"] == []
    # nothing happened
    assert (live / "base (1).md").exists()
    assert (live / "rev (1).md").exists()


def test_layer0_apply_mutates_and_logs(tmp_path):
    org, live, held = _build_tree(tmp_path)
    mp = str(tmp_path / "m.jsonl")
    plan = layer0.run(org_root=str(org), live_roots=[str(live)], held_root=str(held),
                      superseded_root=str(held / "superseded"), manifest_path=mp,
                      apply=True)
    assert plan["skipped"] == []
    # accidental redundant copy deleted; base kept
    assert not (live / "base (1).md").exists()
    assert (live / "base.md").exists()
    # lineage moved cold, original gone from live
    assert not (live / "rev (1).md").exists()
    assert (held / "superseded" / "live" / "rev (1).md").exists()
    ops = [r["op"] for r in _read_manifest(mp)]
    assert "delete" in ops
    assert "move" in ops


def test_layer0_rows_1_to_3_non_markdown_and_excluded_dirs_untouched(tmp_path):
    # REQ-GOV-06 Rows 1, 2, 3
    org = tmp_path / "org"
    live = org / "live"
    held = org / "_held"
    sup = held / "superseded"
    (live / ".git").mkdir(parents=True)
    held.mkdir(parents=True)

    # Row 1: differing non-Markdown pair
    (live / "app.py").write_text("x = 1\n", encoding="utf-8")
    (live / "app (1).py").write_text("x = 2\n", encoding="utf-8")
    # Row 2: identical non-Markdown pair
    (live / "same.bin").write_bytes(b"\x00\x01\x02")
    (live / "same (1).bin").write_bytes(b"\x00\x01\x02")
    # Row 3: differing Markdown pair inside excluded .git dir
    (live / ".git" / "ref.md").write_text("ref A\n", encoding="utf-8")
    (live / ".git" / "ref (1).md").write_text("ref B\n", encoding="utf-8")

    mp = str(tmp_path / "m.jsonl")
    plan = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp, apply=True,
    )
    assert plan["live_delete"] == 0
    assert plan["lineage_move"] == 0
    assert plan["skipped"] == []
    assert _read_manifest(mp) == []
    assert not sup.exists()
    for rel in ("app.py", "app (1).py", "same.bin", "same (1).bin",
                ".git/ref.md", ".git/ref (1).md"):
        assert (live / rel).exists()


def test_layer0_rows_4_5_6_7_markdown_moves_deletes_and_collisions(tmp_path):
    # REQ-GOV-06 Rows 4, 5, 6, 7 & REQ-SEC-02
    org = tmp_path / "org"
    live = org / "live"
    held = org / "_held"
    sup = held / "superseded"
    prov = tmp_path / "_prov"
    live.mkdir(parents=True)
    held.mkdir(parents=True)
    prov.mkdir()

    # Row 4: differing Markdown pair
    (live / "doc.md").write_text("doc v2\n", encoding="utf-8")
    (live / "doc (1).md").write_text("doc v1\n", encoding="utf-8")
    # Row 5: identical Markdown pair
    (live / "dup.md").write_text("identical\n", encoding="utf-8")
    (live / "dup (1).md").write_text("identical\n", encoding="utf-8")
    # Setup for Row 6: first rev (1).md
    (live / "rev.md").write_text("rev latest\n", encoding="utf-8")
    (live / "rev (1).md").write_text("rev first cold\n", encoding="utf-8")
    sha_first = hashing.sha256_file(str(live / "rev (1).md"))

    mp1 = str(prov / "m1.jsonl")
    plan1 = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp1, apply=True,
    )
    assert plan1["live_delete"] == 1
    assert plan1["lineage_move"] == 2
    assert (live / "doc.md").exists() and not (live / "doc (1).md").exists()
    assert (sup / "live" / "doc (1).md").read_text(encoding="utf-8") == "doc v1\n"
    assert (live / "dup.md").exists() and not (live / "dup (1).md").exists()
    assert not (sup / "live" / "dup (1).md").exists()
    rows1 = _read_manifest(mp1)
    assert sum(1 for r in rows1 if r["op"] == "delete" and r["reversible"]) == 1
    assert sum(1 for r in rows1 if r["op"] == "move" and r["reversible"]) == 2

    # Row 6: second differing rev (1).md collides with occupied destination -> <stem>-<sha8>.md
    (live / "rev (1).md").write_text("rev second cold\n", encoding="utf-8")
    sha_second = hashing.sha256_file(str(live / "rev (1).md"))
    sha8_second = sha_second[:8].lower()
    mp2 = str(prov / "m2.jsonl")
    plan2 = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp2, apply=True,
    )
    assert plan2["lineage_move"] == 1
    assert plan2["skipped"] == []
    assert (live / "rev.md").exists() and not (live / "rev (1).md").exists()
    first_cold = sup / "live" / "rev (1).md"
    second_cold = sup / "live" / f"rev (1)-{sha8_second}.md"
    assert first_cold.read_text(encoding="utf-8") == "rev first cold\n"
    assert second_cold.read_text(encoding="utf-8") == "rev second cold\n"
    rows2 = _read_manifest(mp2)
    assert len(rows2) == 1 and rows2[0]["op"] == "move"
    # Both digests resolve cleanly via provenance index
    db = str(tmp_path / "INDEX.sqlite")
    provenance.build(str(prov), db)
    assert provenance.resolve(db, sha_first)["path"] == str(first_cold)
    assert provenance.resolve(db, sha_second)["path"] == str(second_cold)

    # Row 7: both rev (1).md and rev (1)-<sha8>.md occupied -> skip with reason="collision"
    # Overwrite second_cold with distinct sentinel bytes to verify untouched regardless of equality
    second_cold.write_text("PREEXISTING SUFFIXED\n", encoding="utf-8")
    (live / "rev (1).md").write_text("rev second cold\n", encoding="utf-8")
    mp3 = str(prov / "m3.jsonl")
    plan3 = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp3, apply=True,
    )
    assert plan3["lineage_move"] == 0
    assert (live / "rev (1).md").read_text(encoding="utf-8") == "rev second cold\n"
    assert first_cold.read_text(encoding="utf-8") == "rev first cold\n"
    assert second_cold.read_text(encoding="utf-8") == "PREEXISTING SUFFIXED\n"
    assert _read_manifest(mp3) == []
    assert {"src": str(live / "rev (1).md"), "reason": "collision"} in plan3["skipped"]

    # Also verify byte-identical occupied suffixed destination skips with reason="collision"
    second_cold.write_text("rev second cold\n", encoding="utf-8")
    mp4 = str(prov / "m4.jsonl")
    plan4 = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp4, apply=True,
    )
    assert plan4["lineage_move"] == 0
    assert (live / "rev (1).md").read_text(encoding="utf-8") == "rev second cold\n"
    assert _read_manifest(mp4) == []
    assert {"src": str(live / "rev (1).md"), "reason": "collision"} in plan4["skipped"]


def test_layer0_row_8_out_of_root_non_symlink_source_and_dest_escape(tmp_path):
    # REQ-GOV-06 Row 8 & REQ-SEC-02A
    org = tmp_path / "org"
    held = org / "_held"
    sup = held / "superseded"
    outside_live = tmp_path / "outside_live"
    outside_target = tmp_path / "outside_target"
    org.mkdir()
    held.mkdir()
    outside_live.mkdir()
    outside_target.mkdir()

    # Case 8a: non-symlink live_root outside org_root
    (outside_live / "ext.md").write_text("A\n", encoding="utf-8")
    (outside_live / "ext (1).md").write_text("B\n", encoding="utf-8")
    mp_a = str(tmp_path / "m_a.jsonl")
    plan_a = layer0.run(
        org_root=str(org), live_roots=[str(outside_live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp_a, apply=True,
    )
    assert plan_a["lineage_move"] == 0
    assert (outside_live / "ext (1).md").exists()
    assert _read_manifest(mp_a) == []
    assert {"src": str(outside_live / "ext (1).md"), "reason": "escape"} in plan_a["skipped"]

    # Case 8b: destination dir symlink inside superseded_root resolving outside superseded_root
    live = org / "live"
    live.mkdir()
    (live / "doc.md").write_text("v2\n", encoding="utf-8")
    (live / "doc (1).md").write_text("v1\n", encoding="utf-8")
    sup.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(outside_target), str(sup / "live"))
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this host")
    mp_b = str(tmp_path / "m_b.jsonl")
    plan_b = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp_b, apply=True,
    )
    assert plan_b["lineage_move"] == 0
    assert (live / "doc (1).md").exists()
    assert list(outside_target.iterdir()) == []
    assert _read_manifest(mp_b) == []
    assert {"src": str(live / "doc (1).md"), "reason": "escape"} in plan_b["skipped"]

def test_layer0_row_9_symlinks_and_symlinked_ancestors_skipped(tmp_path):
    # REQ-GOV-06 Row 9 & REQ-SEC-02D
    org = tmp_path / "org"
    live = org / "live"
    held = org / "_held"
    sup = held / "superseded"
    outside = tmp_path / "outside"
    live.mkdir(parents=True)
    held.mkdir(parents=True)
    outside.mkdir()

    secret = outside / "secret.md"
    secret.write_text("SECRET LINEAGE\n", encoding="utf-8")
    other = outside / "other.md"
    other.write_text("SHARED DUP\n", encoding="utf-8")

    # Lineage symlink
    (live / "sym.md").write_text("BASE\n", encoding="utf-8")
    sym_lin = live / "sym (1).md"
    try:
        os.symlink(str(secret), str(sym_lin))
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this host")

    # Identical duplicate symlink
    (live / "symdup.md").write_text("SHARED DUP\n", encoding="utf-8")
    sym_dup = live / "symdup (1).md"
    os.symlink(str(other), str(sym_dup))
    mp = str(tmp_path / "m.jsonl")
    plan = layer0.run(
        org_root=str(org), live_roots=[str(live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp, apply=True,
    )
    assert plan["live_delete"] == 0
    assert plan["lineage_move"] == 0
    assert _read_manifest(mp) == []
    assert not sup.exists()
    # Both symlinks and both targets remain completely intact
    assert sym_lin.is_symlink() and secret.read_text(encoding="utf-8") == "SECRET LINEAGE\n"
    assert sym_dup.is_symlink() and other.read_text(encoding="utf-8") == "SHARED DUP\n"
    assert {"src": str(sym_lin), "reason": "symlink"} in plan["skipped"]
    assert {"src": str(sym_dup), "reason": "symlink"} in plan["skipped"]

    # Also test symlinked ancestor live_root inside org_root
    anc_target = outside / "anc_dir"
    anc_target.mkdir()
    (anc_target / "a.md").write_text("X\n", encoding="utf-8")
    (anc_target / "a (1).md").write_text("Y\n", encoding="utf-8")
    sym_live = org / "sym_live"
    os.symlink(str(anc_target), str(sym_live))
    mp2 = str(tmp_path / "m2.jsonl")
    plan2 = layer0.run(
        org_root=str(org), live_roots=[str(sym_live)], held_root=str(held),
        superseded_root=str(sup), manifest_path=mp2, apply=True,
    )
    assert plan2["lineage_move"] == 0
    assert _read_manifest(mp2) == []
    assert (anc_target / "a (1).md").exists()
    assert {"src": str(sym_live / "a (1).md"), "reason": "symlink"} in plan2["skipped"]
