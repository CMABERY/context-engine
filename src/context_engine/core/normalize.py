"""Frontmatter + encoding normalization for the hot surface.

Normalizes artifacts to a unified convention:

* ``id``: ``<id_prefix><slug>`` (lowercased) — prefix is configurable
  (defaults to a generic ``KB-``),
* ``status``: mapped to a unified enum,
* ``distill``: default ``3`` if missing,
* encoding: common UTF-8 mojibake repaired (idempotent),
* ``sources``: optionally backfilled from an extractions map via the provenance
  INDEX.

Everything corpus-specific (the id prefix, the status vocabulary) is a parameter.
"""
from __future__ import annotations

import json
import os
import sqlite3

import yaml

from ..models import DEFAULT_STATUS_MAP, DEFAULT_VALID_STATUSES
from ..utils import manifests as _manifests
from ..utils.frontmatter import normalize_newlines, parse_frontmatter
from ..utils.hashing import sha256_file

# Mojibake replacement table: UTF-8 bytes misread as Windows-1252 (cp1252) or
# Latin-1 -> correct Unicode. Longer/compound sequences precede single-char ones.
_MOJIBAKE_TABLE: list[tuple[str, str]] = [
    # Windows-1252 (cp1252) misread UTF-8 sequences
    ("\u00e2\u20ac\u201d", "\u2014"),   # â€” -> em dash (—)
    ("\u00e2\u20ac\u201c", "\u2013"),   # â€“ -> en dash (–)
    ("\u00e2\u20ac\u2122", "\u2019"),   # â€™ -> right single quote (’)
    ("\u00e2\u20ac\u02dc", "\u2018"),   # â€˜ -> left single quote (‘)
    ("\u00e2\u20ac\u0153", "\u201c"),   # â€œ -> left double quote (“)
    ("\u00e2\u20ac\x9d", "\u201d"),     # â€<0x9d> -> right double quote (”)
    ("\u00e2\u20ac\ufffd", "\u201d"),   # â€<U+FFFD> -> right double quote (”)
    ("\u00e2\u20ac\u00a6", "\u2026"),   # â€¦ -> horizontal ellipsis (…)
    ("\u00e2\u20ac\u00a2", "\u2022"),   # â€¢ -> bullet (•)
    ("\u00e2\u20ac\u2039", ""),         # â€‹ -> zero-width space (remove)
    ("\u00e2\u2020\u2019", "\u2192"),   # â†’ -> right arrow (→)
    # Latin-1 misread UTF-8 sequences
    ("\xe2\x80\x94", "\u2014"),         # em dash
    ("\xe2\x80\x93", "\u2013"),         # en dash
    ("\xe2\x80\x99", "\u2019"),         # right single quote / apostrophe
    ("\xe2\x80\x98", "\u2018"),         # left single quote
    ("\xe2\x80\x9c", "\u201c"),         # left double quote
    ("\xe2\x80\x9d", "\u201d"),         # right double quote
    ("\xe2\x80\xa6", "\u2026"),         # horizontal ellipsis
    ("\xe2\x80\xa2", "\u2022"),         # bullet
    ("\xe2\x80\x8b", ""),               # zero-width space (remove)
    ("\xe2\x86\x92", "\u2192"),         # right arrow
    ("\xc3\xa9", "\xe9"),               # e acute
    ("\xc3\xa0", "\xe0"),               # a grave
    ("\xc3\xb3", "\xf3"),               # o acute
    ("\xc3\xbc", "\xfc"),               # u diaeresis
    ("\xc2\xa0", " "),                  # non-breaking space -> space
    ("\xc2\xb7", "\xb7"),               # middle dot
    ("\ufffd", ""),                     # Unicode replacement char (remove)
]

def apply_id_convention(fm: dict, fallback_slug: str, *,
                        id_prefix: str = "KB-",
                        valid_statuses: list[str] | None = None,
                        status_map: dict[str, str] | None = None,
                        default_status: str = "seeded") -> dict:
    """Return a new frontmatter dict with a prefixed id, unified status, distill default."""
    valid = set(valid_statuses if valid_statuses is not None else DEFAULT_VALID_STATUSES)
    smap = status_map if status_map is not None else DEFAULT_STATUS_MAP
    result = dict(fm)

    existing_id = result.get("id", "")
    if not existing_id or not str(existing_id).startswith(id_prefix):
        slug = (str(existing_id) if existing_id else fallback_slug).lower()
        result["id"] = id_prefix + slug

    raw_status = str(result.get("status", "")).strip().lower()
    if raw_status in valid:
        result["status"] = raw_status
    elif raw_status in smap:
        result["status"] = smap[raw_status]
    else:
        result["status"] = default_status

    if "distill" not in result:
        result["distill"] = 3
    return result


def repair_encoding(text: str) -> str:
    """Fix common UTF-8 mojibake best-effort. Idempotent."""
    for mojibake, correct in _MOJIBAKE_TABLE:
        if mojibake in text:
            text = text.replace(mojibake, correct)
    return text


def sha256_for_path(db: str, query_path: str) -> str | None:
    """Return the sha256 in the provenance INDEX matching ``query_path`` by basename."""
    query_base = os.path.basename(query_path.replace("\\", "/")).lower()
    if not query_base:
        return None
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT sha256, path FROM files").fetchall()
    finally:
        conn.close()
    for sha, stored_path in rows:
        if os.path.basename(stored_path.replace("\\", "/")).lower() == query_base:
            return sha
    return None


def backfill_sources(fm: dict, extractions_json_path: str, db: str) -> dict:
    """Merge resolved provenance entries into ``fm["sources"]`` from extractions.json."""
    if not os.path.isfile(extractions_json_path):
        return fm
    try:
        with open(extractions_json_path, "r", encoding="utf-8") as f:
            entries = json.load(f)
    except (json.JSONDecodeError, OSError):
        return fm

    result = dict(fm)
    existing_sources: list[dict] = list(result.get("sources") or [])
    existing_shas = {s["sha256"] for s in existing_sources if "sha256" in s}
    new_sources = list(existing_sources)
    for entry in entries:
        name = entry.get("name", "")
        path = entry.get("path", name)
        sha = sha256_for_path(db, path) or sha256_for_path(db, name)
        if sha and sha not in existing_shas:
            new_sources.append({"sha256": sha, "title": name, "path": path})
            existing_shas.add(sha)
    result["sources"] = new_sources
    return result


def _split_frontmatter(text: str) -> tuple[dict, str]:
    res = parse_frontmatter(text)
    if res.has_frontmatter and res.valid:
        return res.data, res.body
    return {}, normalize_newlines(text)


def normalize_file(text: str, fallback_slug: str,
                   extractions_json_path: str | None, db: str | None, *,
                   id_prefix: str = "KB-",
                   valid_statuses: list[str] | None = None,
                   status_map: dict[str, str] | None = None,
                   default_status: str = "seeded") -> str:
    """Normalize a single markdown file's text (encoding + LF/CRLF frontmatter)."""
    repaired = repair_encoding(text)
    fm_res = parse_frontmatter(repaired)
    if not fm_res.has_frontmatter or not fm_res.valid or not fm_res.data:
        return repaired
    fm = apply_id_convention(fm_res.data, fallback_slug, id_prefix=id_prefix,
                             valid_statuses=valid_statuses, status_map=status_map,
                             default_status=default_status)
    if extractions_json_path and db:
        fm = backfill_sources(fm, extractions_json_path, db)
    fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).rstrip("\n")
    return "---\n" + fm_yaml + "\n---\n\n" + fm_res.body.lstrip("\n")


def _write_backup(hot_root: str, abs_path: str, old_sha: str, backup_dir: str) -> str:
    """Persist an immutable pre-rewrite backup copy under ``backup_dir``."""
    rel = os.path.relpath(abs_path, hot_root)
    stem, ext = os.path.splitext(rel)
    dst = os.path.abspath(os.path.join(backup_dir, f"{stem}-{old_sha[:8].lower()}{ext}"))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if not os.path.exists(dst):
        with open(abs_path, "rb") as src_fh, open(dst, "wb") as dst_fh:
            dst_fh.write(src_fh.read())
    return dst


def run(hot_root: str, db: str | None, manifest_path: str, apply: bool = False, *,
        extractions_map: dict[str, str] | None = None,
        id_prefix: str = "KB-",
        valid_statuses: list[str] | None = None,
        status_map: dict[str, str] | None = None,
        default_status: str = "seeded",
        backup_dir: str | None = None,
        path_style: str = "native") -> list[dict]:
    """Walk ``hot_root/**/*.md``, normalize each file, return a plan list.

    Skips ``_inbox/`` directories and ``README.md``. On ``apply=True`` writes
    normalized content back and appends a manifest entry per changed file
    recording both ``old_sha256`` and ``new_sha256`` (``REQ-REL-03A``). Logs
    ``reversible=True`` solely when a pre-rewrite cold backup snapshot is
    persisted via ``backup_dir``; otherwise logs ``reversible=False``
    (``REQ-REL-03``).
    """
    plan: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(hot_root):
        dirnames[:] = [d for d in dirnames if d != "_inbox"]
        for name in sorted(filenames):
            if name == "README.md" or not name.lower().endswith(".md"):
                continue
            abs_path = os.path.join(dirpath, name)
            slug = os.path.splitext(name)[0].lower().replace(" ", "-")
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                    original = f.read()
            except OSError:
                continue
            ext_path = extractions_map.get(abs_path) if extractions_map else None
            normalized = normalize_file(
                original, slug, ext_path, db, id_prefix=id_prefix,
                valid_statuses=valid_statuses, status_map=status_map,
                default_status=default_status)
            entry: dict[str, object] = {
                "path": abs_path,
                "slug": slug,
                "changed": normalized != original,
            }
            plan.append(entry)
            if apply and entry["changed"]:
                old_sha = sha256_file(abs_path)
                backup_abs: str | None = None
                if backup_dir:
                    backup_abs = _write_backup(hot_root, abs_path, old_sha, backup_dir)
                with open(abs_path, "w", encoding="utf-8") as f:
                    f.write(normalized)
                new_sha = sha256_file(abs_path)
                size = os.path.getsize(abs_path)
                entry["old_sha256"] = old_sha
                entry["new_sha256"] = new_sha
                if backup_abs is not None:
                    entry["backup_abs"] = backup_abs
                _manifests.append(
                    manifest_path, op="normalize", src_abs=abs_path,
                    dst_abs=abs_path, sha256=new_sha, size_bytes=size,
                    reason="normalize-hot: id-convention+status-enum+encoding-repair",
                    stage="normalize",
                    reversible=backup_abs is not None,
                    path_style=path_style,
                    old_sha256=old_sha,
                    new_sha256=new_sha,
                    backup_abs=backup_abs,
                )
    return plan
