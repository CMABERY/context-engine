"""Built-in local SQLite FTS5 (+ optional semantic hybrid) recall adapter.

Indexes and queries both the Hot Tier (at H2/H3 section granularity with
frontmatter ``aliases`` and typed ``links``) and the Cold Tier (Markdown
documents plus ``context-engine/feed-evidence@1`` JSON records) with **zero**
external CLI executables (``REQ-RET-01``, ``REQ-RET-02``, ``REQ-RET-03``).

Design invariants:

* **Disposable projection (``REQ-REL-05``):** deleting the recall SQLite file
  and re-running :meth:`LocalSqliteAdapter.reindex` reconstructs identical
  recall results solely from the Corpus directories.
* **Atomic replacement + magic check (``REQ-REL-01`` / ``REQ-REL-01A``):**
  rebuilds write into a temp file in the target directory, switch cleanly out
  of WAL before swap (leaving zero sidecars), verify any pre-existing non-empty
  target has SQLite magic bytes, and replace atomically with temp cleanup on
  exception.
* **Concurrent reads + zero-write read-only isolation (``REQ-REL-02`` /
  ``REQ-IF-01``):** every connection enforces ``PRAGMA busy_timeout >= 5000``
  (``TBR-3``); read connections open with ``mode=ro`` + ``PRAGMA query_only=ON``
  so read-only ``pack`` and ``audit`` create zero new files in the index
  directory.
* **Optional hybrid semantic fusion (``REQ-RET-04`` / ``REQ-MNT-02``):**
  when ``semantic_enabled=True``, fuses dense cosine similarity (using either
  an injected embedder or the optional ``[embeddings]`` extra ``fastembed``
  ``AllMiniLM-L6-V2``) with FTS5 lexical BM25 over the **union** of candidates
  via Reciprocal Rank Fusion (RRF).
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import struct
import tempfile
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

from ..core.chunk_lint import _split_sections
from ..models import EngineConfig
from ..utils.frontmatter import normalize_newlines, parse_frontmatter
from ..utils.hashing import dir_excluded, sha256_bytes
from ..utils.paths import to_local

SCHEMA_VERSION = "local-sqlite@1"
FEED_EVIDENCE_SCHEMA = "context-engine/feed-evidence@1"
FINDING_SCHEMA = "context-engine/finding@1"
FEEDBACK_SCHEMA = "context-engine/feedback@1"
LINK_TYPES: tuple[str, ...] = ("related", "supersedes", "derived_from")
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SKIP_HOT_BASENAMES = {"README.md", "_README.md"}
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_RRF_K = 60.0

Embedder = Callable[[list[str]], list[list[float]]]


def _is_sqlite(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == _SQLITE_MAGIC
    except OSError:
        return False


def _sqlite_ro_uri(path: str, *, immutable: bool = False) -> str:
    abs_p = os.path.abspath(path).replace("\\", "/")
    if not abs_p.startswith("/"):
        abs_p = "/" + abs_p
    encoded = quote(abs_p, safe="/:")
    suffix = "&immutable=1" if immutable else ""
    return f"file:{encoded}?mode=ro{suffix}"


def _open_readonly(db_path: str, busy_timeout_ms: int) -> sqlite3.Connection:
    effective_ms = max(int(busy_timeout_ms), 5000)
    timeout_s = effective_ms / 1000.0
    try:
        conn = sqlite3.connect(
            _sqlite_ro_uri(db_path, immutable=False),
            uri=True,
            timeout=timeout_s,
        )
        conn.execute(f"PRAGMA busy_timeout = {effective_ms}")
        conn.execute("PRAGMA query_only = ON")
        # Probe schema readability; a WAL-mode DB inside a read-only directory
        # without -shm needs immutable=1 to read with zero writes.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn_imm = sqlite3.connect(
            _sqlite_ro_uri(db_path, immutable=True),
            uri=True,
            timeout=timeout_s,
        )
        conn_imm.execute(f"PRAGMA busy_timeout = {effective_ms}")
        conn_imm.execute("PRAGMA query_only = ON")
        return conn_imm


def _pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def _unpack_vector(blob: bytes) -> tuple[float, ...]:
    n = len(blob) // 4
    if n <= 0:
        return ()
    return struct.unpack(f"<{n}f", blob)


def _cosine_similarity(
    a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]
) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 0.0:
        return 0.0
    return dot / denom


def _bm25_to_score(bm25_value: float) -> float:
    """Convert SQLite FTS5 ``bm25()`` (more negative = better) to monotonic ``(0, 1)``."""
    raw = -float(bm25_value)
    return 0.5 + 0.5 * (raw / (1.0 + abs(raw)))


def _build_fts_query(query: str) -> str:
    """Sanitize raw query into a safe FTS5 MATCH expression."""
    seen: set[str] = set()
    terms: list[str] = []
    for tok in _TOKEN_RE.findall(query):
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            terms.append(f'"{tok}"')
    if not terms:
        return ""
    return " OR ".join(terms)


def _extract_aliases(fm_data: dict[str, Any]) -> list[str]:
    raw = fm_data.get("aliases")
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _extract_links(fm_data: dict[str, Any]) -> list[dict[str, str]]:
    """Extract typed links (``related``, ``supersedes``, ``derived_from``)."""
    links: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(rel_type: str, target: Any) -> None:
        rt = str(rel_type).strip().lower()
        t = str(target).strip()
        if rt in LINK_TYPES and t and (rt, t) not in seen:
            seen.add((rt, t))
            links.append({"type": rt, "target": t})

    raw_links = fm_data.get("links")
    if isinstance(raw_links, dict):
        for rel_type, targets in raw_links.items():
            if isinstance(targets, list):
                for tgt in targets:
                    _add(rel_type, tgt)
            elif targets is not None:
                _add(rel_type, targets)
    elif isinstance(raw_links, list):
        for item in raw_links:
            if isinstance(item, dict):
                rel_type = item.get("type") or item.get("rel") or ""
                target = item.get("target") or item.get("id") or item.get("path") or ""
                _add(str(rel_type), target)

    # Also honor top-level shorthand keys (e.g. ``supersedes: KB-old``) if present.
    for rel_type in LINK_TYPES:
        top_val = fm_data.get(rel_type)
        if isinstance(top_val, list):
            for tgt in top_val:
                _add(rel_type, tgt)
        elif isinstance(top_val, str) and top_val.strip():
            _add(rel_type, top_val)

    return links


def _extract_h1_title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip() or fallback
    return fallback


def _extract_hot_sections(text: str, title: str) -> list[tuple[str, int, str]]:
    """Split a hot artifact into ``(heading, section_idx, section_body)`` units.

    Uses the fence-aware H2/H3 splitter from :mod:`context_engine.core.chunk_lint`
    after stripping leading YAML frontmatter so fenced ``##`` code lines never
    create spurious chunks.
    """
    fm = parse_frontmatter(text)
    body = fm.body if (fm.has_frontmatter and fm.valid) else normalize_newlines(text)
    raw_sections = _split_sections(body)
    out: list[tuple[str, int, str]] = []
    idx = 0
    for heading, sec_body in raw_sections:
        stripped = sec_body.strip()
        if not stripped:
            continue
        if heading is None:
            # Drop pure "# Title" preamble if real H2/H3 sections follow
            non_title = [
                ln for ln in stripped.splitlines()
                if ln.strip() and not ln.strip().startswith("# ")
            ]
            if not non_title and any(h is not None for h, _ in raw_sections):
                continue
            label = title
        else:
            label = heading.strip().lstrip("#").strip() or title
        out.append((label, idx, stripped))
        idx += 1
    if not out and body.strip():
        out.append((title, 0, body.strip()))
    return out


def _dedupe_roots(roots: list[str]) -> list[str]:
    """Deduplicate cold roots, dropping any root already contained inside another."""
    resolved: list[tuple[str, str]] = []
    seen_real: set[str] = set()
    for raw in roots:
        if not raw:
            continue
        local = os.path.abspath(to_local(raw))
        real = os.path.realpath(local)
        if real in seen_real:
            continue
        seen_real.add(real)
        resolved.append((local, real))

    # Keep outermost roots first so nested sub-roots are not double-indexed
    resolved.sort(key=lambda pair: len(pair[1]))
    kept: list[tuple[str, str]] = []
    for local, real in resolved:
        contained = False
        for _k_local, k_real in kept:
            try:
                if os.path.commonpath([real, k_real]) == k_real:
                    contained = True
                    break
            except ValueError:
                continue
        if not contained:
            kept.append((local, real))
    return [local for local, _ in kept]


_EMBEDDER_CACHE: dict[str, Embedder] = {}
_EMBEDDER_CACHE_LOCK = threading.Lock()
_FASTEMBED_BATCH_SIZE = 32
_FASTEMBED_MAX_CHARS = 2048


def _try_load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Load the optional ``sqlite-vec`` extension onto ``conn`` if available."""
    if not hasattr(conn, "enable_load_extension"):
        return False
    try:
        import sqlite_vec
    except ImportError:
        return False
    try:
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
    except (AttributeError, OSError, sqlite3.Error):
        return False
    return True


def _default_fastembed_embedder(model_name: str) -> Embedder:
    """Lazily load and cache ``fastembed.TextEmbedding`` from ``[embeddings]`` extra."""
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise RuntimeError(
            "Semantic retrieval requires the optional [embeddings] extra "
            "(pip install 'context-engine[embeddings]')."
        ) from exc

    with _EMBEDDER_CACHE_LOCK:
        cached = _EMBEDDER_CACHE.get(model_name)
        if cached is not None:
            return cached
        threads = min(4, max(1, os.cpu_count() or 1))
        model = TextEmbedding(model_name=model_name, threads=threads)

        def _embed(texts: list[str]) -> list[list[float]]:
            if not texts:
                return []
            clipped = [t[:_FASTEMBED_MAX_CHARS] for t in texts]
            if len(clipped) <= 1:
                return [
                    list(map(float, vec))
                    for vec in model.embed(clipped, batch_size=_FASTEMBED_BATCH_SIZE)
                ]
            # Sort by length before batching to minimize ONNX padding waste, then restore order.
            order = sorted(range(len(clipped)), key=lambda idx: len(clipped[idx]))
            sorted_texts = [clipped[idx] for idx in order]
            out: list[list[float]] = [[] for _ in clipped]
            for pos, vec in enumerate(
                model.embed(sorted_texts, batch_size=_FASTEMBED_BATCH_SIZE)
            ):
                out[order[pos]] = list(map(float, vec))
            return out

        _EMBEDDER_CACHE[model_name] = _embed
        return _embed


def _atomic_replace_with_retry(src: str, dst: str, busy_timeout_ms: int) -> None:
    """Atomically replace ``dst`` with ``src``.

    Uses :func:`os.replace` on POSIX and uncontended Windows paths. On Windows,
    if concurrent readers hold ``dst`` open so NTFS refuses ``os.replace``,
    falls back to SQLite's transactional :meth:`sqlite3.Connection.backup`
    under ``PRAGMA busy_timeout`` so active readers never stall or error.
    """
    effective_ms = max(int(busy_timeout_ms), 5000)
    for attempt in range(3):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt < 2:
                time.sleep(0.01 * (attempt + 1))
                continue
            if os.name != "nt" or not os.path.exists(dst):
                raise
            timeout_s = effective_ms / 1000.0
            src_conn = sqlite3.connect(
                _sqlite_ro_uri(src, immutable=False), uri=True, timeout=timeout_s
            )
            dst_conn = sqlite3.connect(dst, timeout=timeout_s)
            try:
                dst_conn.execute(f"PRAGMA busy_timeout = {effective_ms}")
                src_conn.backup(dst_conn)
                dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst_conn.execute("PRAGMA journal_mode = DELETE")
            finally:
                dst_conn.close()
                src_conn.close()
            return


class LocalSqliteAdapter:
    """Built-in standalone SQLite FTS5 (+ optional semantic hybrid) recall adapter."""

    backend_name: str = "local_sqlite"

    def __init__(
        self,
        config: EngineConfig,
        *,
        db_path: Optional[str] = None,
        embedder: Optional[Embedder] = None,
    ) -> None:
        self._config = config
        self._db_path = db_path or self._resolve_db_path(config)
        self._embedder = embedder
        self._custom_embedder = embedder is not None

    @staticmethod
    def _resolve_db_path(config: EngineConfig) -> str:
        if config.recall.db_path:
            return os.path.abspath(to_local(config.recall.db_path))
        if config.index_db:
            return os.path.join(
                os.path.dirname(os.path.abspath(to_local(config.index_db))),
                "recall.sqlite",
            )
        if config.manifests_dir:
            return os.path.join(
                os.path.abspath(to_local(config.manifests_dir)),
                "recall.sqlite",
            )
        if config.hot_root:
            return os.path.join(
                os.path.dirname(os.path.abspath(to_local(config.hot_root))),
                "recall.sqlite",
            )
        return os.path.abspath("recall.sqlite")

    @property
    def db_path(self) -> str:
        return self._db_path

    def _cold_root_entries(self) -> list[tuple[str, str]]:
        raw_roots = list(self._config.recall.cold_roots)
        if not raw_roots:
            for candidate in (
                self._config.held_root,
                self._config.superseded_root,
                self._config.near_dup_cold,
            ):
                if candidate:
                    raw_roots.append(candidate)
        if self._config.ingest_root:
            raw_roots.append(self._config.ingest_root)
        deduped = _dedupe_roots(raw_roots)
        return [(f"cold-{i}", root) for i, root in enumerate(deduped)]

    def collection_roots(self) -> dict[str, str]:
        roots: dict[str, str] = {}
        if self._config.hot_root:
            roots["hot"] = os.path.abspath(to_local(self._config.hot_root))
        for coll_name, root in self._cold_root_entries():
            roots[coll_name] = root
        return roots

    def _get_embedder(self) -> Optional[Embedder]:
        if not self._config.recall.semantic_enabled:
            return None
        if self._embedder is None:
            self._embedder = _default_fastembed_embedder(
                self._config.recall.embedding_model
            )
        return self._embedder

    def probe(self) -> dict[str, Any]:
        """Report local SQLite recall availability without touching disk."""
        if not os.path.isfile(self._db_path):
            return {
                "available": False,
                "backend": self.backend_name,
                "db_path": self._db_path,
                "detail": f"local recall index not built yet ({self._db_path})",
            }
        if os.path.getsize(self._db_path) > 0 and not _is_sqlite(self._db_path):
            return {
                "available": False,
                "backend": self.backend_name,
                "db_path": self._db_path,
                "detail": f"recall db path is not a valid SQLite database ({self._db_path})",
            }
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _open_readonly(self._db_path, self._config.recall.busy_timeout_ms)
            hot_cnt = conn.execute("SELECT COUNT(*) FROM hot_sections").fetchone()[0]
            emb_cnt = conn.execute(
                "SELECT COUNT(*) FROM hot_sections WHERE embedding IS NOT NULL"
            ).fetchone()[0]
            cold_cnt = conn.execute("SELECT COUNT(*) FROM cold_docs").fetchone()[0]
            has_vec = _try_load_sqlite_vec(conn)
            if emb_cnt:
                vec_label = "sqlite-vec" if has_vec else "python-cosine"
                detail = (
                    f"local_sqlite ready ({hot_cnt} hot sections, {emb_cnt} embedded, "
                    f"{cold_cnt} cold docs, {vec_label})"
                )
            else:
                detail = f"local_sqlite ready ({hot_cnt} hot sections, {cold_cnt} cold docs)"
            return {
                "available": True,
                "backend": self.backend_name,
                "db_path": self._db_path,
                "embedded_sections": int(emb_cnt),
                "sqlite_vec": has_vec,
                "detail": detail,
            }
        except sqlite3.Error as exc:
            return {
                "available": False,
                "backend": self.backend_name,
                "db_path": self._db_path,
                "detail": f"sqlite error: {exc}",
            }
        finally:
            if conn is not None:
                conn.close()

    def reindex(self, *, apply: bool = True) -> dict[str, Any]:
        """Rebuild the disposable local SQLite recall index atomically."""
        hot_root = (
            os.path.abspath(to_local(self._config.hot_root))
            if self._config.hot_root
            else None
        )
        cold_entries = self._cold_root_entries()
        plan = {
            "backend": self.backend_name,
            "db_path": self._db_path,
            "hot_root": hot_root,
            "cold_roots": [root for _, root in cold_entries],
            "semantic_enabled": self._config.recall.semantic_enabled,
        }
        if not apply:
            return {"planned": plan}

        db_abs = os.path.abspath(self._db_path)
        if (
            os.path.exists(db_abs)
            and os.path.getsize(db_abs) > 0
            and not _is_sqlite(db_abs)
        ):
            raise ValueError(
                f"refusing to overwrite a non-sqlite file at the recall index path: "
                f"{db_abs}. Point recall.db_path at a dedicated database location."
            )

        embedder = self._get_embedder()
        cached_vectors: dict[tuple[str, int, str], bytes] = {}
        if (
            embedder is not None
            and not self._custom_embedder
            and os.path.isfile(db_abs)
            and _is_sqlite(db_abs)
        ):
            cached_vectors = self._load_cached_embeddings(
                db_abs, self._config.recall.embedding_model
            )
        out_dir = os.path.dirname(db_abs)
        os.makedirs(out_dir, exist_ok=True)
        busy_ms = max(int(self._config.recall.busy_timeout_ms), 5000)

        fd, tmp_db = tempfile.mkstemp(prefix=".recall-", suffix=".sqlite.tmp", dir=out_dir)
        os.close(fd)
        conn: Optional[sqlite3.Connection] = None
        hot_docs_count = 0
        hot_sections_count = 0
        cold_docs_count = 0

        try:
            conn = sqlite3.connect(tmp_db, timeout=busy_ms / 1000.0)
            conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            self._create_schema(conn)

            if hot_root and os.path.isdir(hot_root):
                hot_docs_count, hot_sections_count = self._index_hot(
                    conn, hot_root, embedder, cached_vectors=cached_vectors
                )
            for coll_name, cold_root in cold_entries:
                if os.path.isdir(cold_root):
                    cold_docs_count += self._index_cold(conn, coll_name, cold_root)
            conn.execute("INSERT INTO hot_fts(hot_fts) VALUES('optimize')")
            conn.execute("INSERT INTO cold_fts(cold_fts) VALUES('optimize')")

            model_tag = (
                self._config.recall.embedding_model
                if (embedder is not None and not self._custom_embedder)
                else ""
            )
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema", SCHEMA_VERSION),
                    ("hot_root", hot_root or ""),
                    ("cold_roots", json.dumps(cold_entries)),
                    ("semantic_enabled", "1" if embedder is not None else "0"),
                    ("embedding_model", model_tag),
                ],
            )
            conn.commit()
            # Flush WAL and switch cleanly to rollback journal before atomic swap
            # so read-only queries never require or create -wal/-shm sidecars.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.close()
            conn = None

            _atomic_replace_with_retry(tmp_db, db_abs, busy_ms)
        finally:
            if conn is not None:
                conn.close()
            for suffix in ("", "-wal", "-shm", "-journal"):
                cand = tmp_db + suffix
                if os.path.exists(cand):
                    try:
                        os.unlink(cand)
                    except OSError:
                        pass
        return {
            "ok": True,
            "backend": self.backend_name,
            "db_path": db_abs,
            "hot_docs": hot_docs_count,
            "hot_sections": hot_sections_count,
            "cold_docs": cold_docs_count,
            "semantic_enabled": embedder is not None,
        }

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE hot_docs (
                doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                rel_path TEXT UNIQUE NOT NULL,
                abs_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                artifact_id TEXT NOT NULL,
                title TEXT NOT NULL,
                domain TEXT NOT NULL,
                admissibility TEXT NOT NULL,
                aliases_json TEXT NOT NULL,
                links_json TEXT NOT NULL
            );
            CREATE TABLE hot_sections (
                section_id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id INTEGER NOT NULL REFERENCES hot_docs(doc_id),
                heading TEXT NOT NULL,
                section_idx INTEGER NOT NULL,
                embedding BLOB
            );
            CREATE VIRTUAL TABLE hot_fts USING fts5(
                title,
                heading,
                aliases,
                body,
                domain,
                content='',
                tokenize='porter unicode61'
            );
            CREATE TABLE cold_docs (
                cold_id INTEGER PRIMARY KEY AUTOINCREMENT,
                collection TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                doc_kind TEXT NOT NULL,
                title TEXT NOT NULL,
                admissibility TEXT NOT NULL,
                advisory INTEGER NOT NULL,
                is_truth_source INTEGER NOT NULL,
                work_unit_id TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                sources_json TEXT NOT NULL,
                finding_id TEXT NOT NULL DEFAULT '',
                investigation_id TEXT NOT NULL DEFAULT '',
                citations_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE VIRTUAL TABLE cold_fts USING fts5(
                title,
                body,
                work_unit_id,
                source_ref,
                content='',
                tokenize='porter unicode61'
            );
            """
        )

    def _load_cached_embeddings(
        self, db_path: str, expected_model: str
    ) -> dict[tuple[str, int, str], bytes]:
        """Read reusable section embeddings keyed by ``(doc_sha256, section_idx, title)``."""
        if not expected_model:
            return {}
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _open_readonly(db_path, self._config.recall.busy_timeout_ms)
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'embedding_model'"
            ).fetchone()
            if not row or str(row[0]) != expected_model:
                return {}
            rows = conn.execute(
                """
                SELECT d.sha256, s.section_idx, d.title, s.embedding
                FROM hot_sections s
                JOIN hot_docs d ON d.doc_id = s.doc_id
                WHERE s.embedding IS NOT NULL
                """
            ).fetchall()
            return {
                (str(r[0]), int(r[1]), str(r[2])): bytes(r[3])
                for r in rows
                if r[3] is not None
            }
        except sqlite3.Error:
            return {}
        finally:
            if conn is not None:
                conn.close()

    def _index_hot(
        self,
        conn: sqlite3.Connection,
        hot_root: str,
        embedder: Optional[Embedder],
        *,
        cached_vectors: Optional[dict[tuple[str, int, str], bytes]] = None,
    ) -> tuple[int, int]:
        excludes = list(self._config.exclude_globs)
        doc_count = 0
        pending_sections: list[tuple[int, str, int, str, str, str, str, str]] = []

        for dirpath, dirnames, filenames in os.walk(hot_root):
            rel_dir = os.path.relpath(dirpath, hot_root).replace(os.sep, "/")
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d == "_inbox":
                    continue
                rel_sub = d if rel_dir == "." else f"{rel_dir}/{d}"
                if not dir_excluded(rel_sub, excludes):
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for name in sorted(filenames):
                if not name.lower().endswith(".md") or name in _SKIP_HOT_BASENAMES:
                    continue
                abs_path = os.path.join(dirpath, name)
                rel_posix = os.path.relpath(abs_path, hot_root).replace(os.sep, "/")
                try:
                    with open(abs_path, "rb") as fh:
                        raw_bytes = fh.read()
                except OSError:
                    continue

                sha = sha256_bytes(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")
                fm = parse_frontmatter(text)
                fm_data = fm.data if (fm.has_frontmatter and fm.valid) else {}

                fallback_title = os.path.splitext(name)[0]
                body_for_title = (
                    fm.body if (fm.has_frontmatter and fm.valid) else normalize_newlines(text)
                )
                title = str(fm_data.get("title") or "").strip() or _extract_h1_title(
                    body_for_title, fallback_title
                )
                artifact_id = str(fm_data.get("id") or "").strip()
                parts = rel_posix.split("/")
                domain = parts[0] if len(parts) >= 2 else ""
                admissibility = str(fm_data.get("admissibility") or "internal").strip().lower()
                aliases = _extract_aliases(fm_data)
                links = _extract_links(fm_data)
                aliases_text = " ".join(aliases)

                cur = conn.execute(
                    "INSERT INTO hot_docs(rel_path, abs_path, sha256, artifact_id, title, "
                    "domain, admissibility, aliases_json, links_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rel_posix,
                        abs_path,
                        sha,
                        artifact_id,
                        title,
                        domain,
                        admissibility,
                        json.dumps(aliases, ensure_ascii=False),
                        json.dumps(links, ensure_ascii=False),
                    ),
                )
                doc_id = int(cur.lastrowid or 0)
                doc_count += 1

                for heading, sec_idx, sec_body in _extract_hot_sections(text, title):
                    pending_sections.append(
                        (doc_id, heading, sec_idx, sec_body, title, aliases_text, domain, sha)
                    )

        embeddings: list[Optional[bytes]] = [None] * len(pending_sections)
        if embedder is not None and pending_sections:
            cache = cached_vectors or {}
            to_embed_indices: list[int] = []
            to_embed_texts: list[str] = []
            for idx_row, row in enumerate(pending_sections):
                _doc_id, heading, sec_idx, sec_body, title, aliases_text, _dom, sha = row
                hit = cache.get((sha, sec_idx, title))
                if hit is not None:
                    embeddings[idx_row] = hit
                else:
                    to_embed_indices.append(idx_row)
                    to_embed_texts.append(
                        f"{title}\n{heading}\n{aliases_text}\n{sec_body}".strip()
                    )
            if to_embed_texts:
                vectors = embedder(to_embed_texts)
                for pos, vec in enumerate(vectors):
                    embeddings[to_embed_indices[pos]] = _pack_vector(vec)

        for idx_row, row in enumerate(pending_sections):
            doc_id, heading, sec_idx, sec_body, title, aliases_text, domain, _sha = row
            cur_sec = conn.execute(
                "INSERT INTO hot_sections(doc_id, heading, section_idx, embedding) "
                "VALUES (?, ?, ?, ?)",
                (doc_id, heading, sec_idx, embeddings[idx_row]),
            )
            section_id = int(cur_sec.lastrowid or 0)
            conn.execute(
                "INSERT INTO hot_fts(rowid, title, heading, aliases, body, domain) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (section_id, title, heading, aliases_text, sec_body, domain),
            )

        return doc_count, len(pending_sections)

    def _index_cold(
        self,
        conn: sqlite3.Connection,
        collection: str,
        cold_root: str,
    ) -> int:
        excludes = list(self._config.exclude_globs)
        count = 0
        for dirpath, dirnames, filenames in os.walk(cold_root):
            rel_dir = os.path.relpath(dirpath, cold_root).replace(os.sep, "/")
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                rel_sub = d if rel_dir == "." else f"{rel_dir}/{d}"
                if not dir_excluded(rel_sub, excludes):
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for name in sorted(filenames):
                low = name.lower()
                if not (low.endswith(".md") or low.endswith(".json")):
                    continue
                abs_path = os.path.join(dirpath, name)
                rel_posix = os.path.relpath(abs_path, cold_root).replace(os.sep, "/")
                try:
                    with open(abs_path, "rb") as fh:
                        raw_bytes = fh.read()
                except OSError:
                    continue

                sha = sha256_bytes(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")

                finding_id = ""
                investigation_id = ""
                citations_json = "[]"

                if low.endswith(".json"):
                    try:
                        payload = json.loads(text)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    schema = payload.get("schema")
                    if schema == FEEDBACK_SCHEMA:
                        # REQ-RET-06: Feedback records never enter live recall rankings.
                        continue
                    if schema == FEED_EVIDENCE_SCHEMA:
                        kind = str(payload.get("kind") or "").strip()
                        wu_id = str(payload.get("work_unit_id") or "").strip()
                        source_ref = str(payload.get("source_ref") or "").strip()
                        summary = str(payload.get("summary") or "").strip()
                        custody = str(payload.get("custody_note") or "").strip()
                        title = f"{kind}: {wu_id}".strip(": ") or os.path.splitext(name)[0]
                        body = "\n".join(p for p in (summary, custody, source_ref) if p)
                        admissibility = str(
                            payload.get("admissibility") or "internal"
                        ).strip().lower()
                        advisory = 1 if payload.get("advisory", True) else 0
                        is_truth = 1 if payload.get("is_truth_source", False) else 0
                        sources_json = json.dumps(
                            payload.get("sources") or [], ensure_ascii=False
                        )
                        doc_kind = FEED_EVIDENCE_SCHEMA
                    elif schema == FINDING_SCHEMA:
                        finding_id = str(payload.get("finding_id") or "").strip()
                        investigation_id = str(payload.get("investigation_id") or "").strip()
                        lede = str(payload.get("lede") or "").strip()
                        detail = str(payload.get("detail") or "").strip()
                        raw_cits = payload.get("citations")
                        cits_list = raw_cits if isinstance(raw_cits, list) else []
                        cit_text = "\n".join(
                            f"{c.get('title', '')} {c.get('uri', '')}".strip()
                            for c in cits_list
                            if isinstance(c, dict)
                        )
                        title = (
                            str(payload.get("title") or "").strip()
                            or lede[:80]
                            or finding_id
                            or os.path.splitext(name)[0]
                        )
                        body = "\n".join(p for p in (lede, detail, cit_text) if p)
                        wu_id = investigation_id
                        source_ref = finding_id
                        admissibility = str(
                            payload.get("admissibility") or ""
                        ).strip().lower()
                        advisory = 1 if payload.get("advisory", True) else 0
                        is_truth = 1 if payload.get("is_truth_source", False) else 0
                        sources_json = json.dumps(
                            payload.get("sources") or [], ensure_ascii=False
                        )
                        citations_json = json.dumps(cits_list, ensure_ascii=False)
                        doc_kind = FINDING_SCHEMA
                    else:
                        continue
                else:
                    fm = parse_frontmatter(text)
                    fm_data = fm.data if (fm.has_frontmatter and fm.valid) else {}
                    body = (
                        fm.body
                        if (fm.has_frontmatter and fm.valid)
                        else normalize_newlines(text)
                    )
                    title = str(fm_data.get("title") or "").strip() or _extract_h1_title(
                        body, os.path.splitext(name)[0]
                    )
                    admissibility = str(
                        fm_data.get("admissibility") or "internal"
                    ).strip().lower()
                    advisory = 0
                    is_truth = 0
                    wu_id = ""
                    source_ref = ""
                    sources_json = json.dumps(fm_data.get("sources") or [], ensure_ascii=False)
                    doc_kind = "markdown"

                cur = conn.execute(
                    "INSERT INTO cold_docs(collection, rel_path, abs_path, sha256, doc_kind, "
                    "title, admissibility, advisory, is_truth_source, work_unit_id, "
                    "source_ref, sources_json, finding_id, investigation_id, citations_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        collection,
                        rel_posix,
                        abs_path,
                        sha,
                        doc_kind,
                        title,
                        admissibility,
                        advisory,
                        is_truth,
                        wu_id,
                        source_ref,
                        sources_json,
                        finding_id,
                        investigation_id,
                        citations_json,
                    ),
                )
                cold_id = int(cur.lastrowid or 0)
                conn.execute(
                    "INSERT INTO cold_fts(rowid, title, body, work_unit_id, source_ref) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cold_id, title, body, wu_id, source_ref),
                )
                count += 1
        return count

    def recall(
        self,
        query: str,
        *,
        include_cold: bool = True,
    ) -> dict[str, Any]:
        """Run hot (section-level FTS5 + optional RRF semantic) and cold recall."""
        if not os.path.isfile(self._db_path):
            return {
                "ok": False,
                "hot": [],
                "cold": [],
                "tiers": [],
                "weak_hot": True,
                "error": {
                    "code": "index_missing",
                    "error": f"local recall index not found: {self._db_path}",
                },
                "errors": [
                    {
                        "code": "index_missing",
                        "error": f"local recall index not found: {self._db_path}",
                    }
                ],
                "timed_out": False,
            }

        fts_query = _build_fts_query(query)
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _open_readonly(self._db_path, self._config.recall.busy_timeout_ms)
            hot_hits = self._query_hot(conn, query, fts_query)
            cold_hits = (
                self._query_cold(conn, fts_query, hot_hits)
                if include_cold
                else []
            )
        except sqlite3.Error as exc:
            err = {"code": "sqlite_error", "error": f"sqlite recall failed: {exc}"}
            return {
                "ok": False,
                "hot": [],
                "cold": [],
                "tiers": [],
                "weak_hot": True,
                "error": err,
                "errors": [err],
                "timed_out": False,
            }
        finally:
            if conn is not None:
                conn.close()

        tiers: list[str] = []
        if hot_hits:
            tiers.append("hot")
        if cold_hits:
            tiers.append("cold")

        weak_hot = (not hot_hits) or (
            float(hot_hits[0]["score"]) < self._config.recall.rerank_floor
        )
        return {
            "ok": True,
            "hot": hot_hits,
            "cold": cold_hits,
            "tiers": tiers,
            "weak_hot": weak_hot,
            "error": None,
            "errors": [],
            "timed_out": False,
        }

    def _query_hot(
        self,
        conn: sqlite3.Connection,
        raw_query: str,
        fts_query: str,
    ) -> list[dict[str, Any]]:
        hot_cap = max(int(self._config.recall.hot_cap), 1)
        lex_limit = max(hot_cap * 3, 50)

        lex_rows: list[tuple[int, float]] = []
        if fts_query:
            rows = conn.execute(
                "SELECT rowid, bm25(hot_fts, 2.0, 2.0, 3.0, 1.0, 0.5) AS rank_val "
                "FROM hot_fts WHERE hot_fts MATCH ? "
                "ORDER BY rank_val ASC LIMIT ?",
                (fts_query, lex_limit),
            ).fetchall()
            lex_rows = [(int(r[0]), _bm25_to_score(float(r[1]))) for r in rows]

        embedder = self._get_embedder()
        if embedder is not None:
            sem_rows = self._semantic_candidates(conn, raw_query, embedder, lex_limit)
            ranked = self._fuse_rrf(lex_rows, sem_rows)[:hot_cap]
        else:
            ranked = lex_rows[:hot_cap]

        if not ranked:
            return []

        sec_ids = [sid for sid, _ in ranked]
        placeholders = ",".join("?" for _ in sec_ids)
        meta_rows = conn.execute(
            f"""
            SELECT s.section_id, s.heading, s.section_idx,
                   d.rel_path, d.sha256, d.artifact_id, d.title, d.domain,
                   d.aliases_json, d.links_json
            FROM hot_sections s
            JOIN hot_docs d ON d.doc_id = s.doc_id
            WHERE s.section_id IN ({placeholders})
            """,
            sec_ids,
        ).fetchall()
        by_id = {int(r[0]): r for r in meta_rows}

        hits: list[dict[str, Any]] = []
        for sid, score in ranked:
            r = by_id.get(sid)
            if r is None:
                continue
            rel_path = str(r[3])
            hits.append(
                {
                    "path": f"local://hot/{rel_path}",
                    "rel_path": rel_path,
                    "score": round(float(score), 6),
                    "sha256": str(r[4]),
                    "artifact_id": str(r[5]),
                    "title": str(r[6]),
                    "domain": str(r[7]),
                    "heading": str(r[1]),
                    "section_idx": int(r[2]),
                    "aliases": json.loads(str(r[8])),
                    "links": json.loads(str(r[9])),
                    "tier": "hot",
                }
            )
        return hits

    @staticmethod
    def _semantic_candidates(
        conn: sqlite3.Connection,
        raw_query: str,
        embedder: Embedder,
        limit: int,
    ) -> list[tuple[int, float]]:
        q_vecs = embedder([raw_query])
        if not q_vecs or not q_vecs[0]:
            return []
        q_vec = q_vecs[0]
        if _try_load_sqlite_vec(conn):
            q_blob = _pack_vector(q_vec)
            try:
                rows = conn.execute(
                    """
                    SELECT section_id, sim
                    FROM (
                        SELECT section_id, (1.0 - vec_distance_cosine(embedding, ?)) AS sim
                        FROM hot_sections
                        WHERE embedding IS NOT NULL
                    )
                    WHERE sim IS NOT NULL AND sim > 0.0
                    ORDER BY sim DESC, section_id ASC
                    LIMIT ?
                    """,
                    (q_blob, limit),
                ).fetchall()
                return [(int(r[0]), float(r[1])) for r in rows]
            except sqlite3.Error:
                # Fall back to pure-Python cosine on mismatched dims or SQLite errors.
                pass
        scored: list[tuple[int, float]] = []
        for sid, blob in conn.execute(
            "SELECT section_id, embedding FROM hot_sections WHERE embedding IS NOT NULL"
        ):
            sim = _cosine_similarity(q_vec, _unpack_vector(blob))
            if sim > 0.0:
                scored.append((int(sid), sim))
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:limit]

    @staticmethod
    def _fuse_rrf(
        lex_ranked: list[tuple[int, float]],
        sem_ranked: list[tuple[int, float]],
    ) -> list[tuple[int, float]]:
        """Reciprocal Rank Fusion over the union of lexical and semantic candidates."""
        scores: dict[int, float] = {}
        for rank, (sid, _s) in enumerate(lex_ranked, start=1):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (_RRF_K + rank)
        for rank, (sid, _s) in enumerate(sem_ranked, start=1):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (_RRF_K + rank)
        max_possible = 2.0 / (_RRF_K + 1.0)
        fused = [(sid, val / max_possible) for sid, val in scores.items()]
        fused.sort(key=lambda pair: (-pair[1], pair[0]))
        return fused

    def _query_cold(
        self,
        conn: sqlite3.Connection,
        fts_query: str,
        hot_hits: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not fts_query:
            return []
        cold_cap = max(int(self._config.recall.cold_cap), 1)
        fetch_limit = max(cold_cap * 3, 25)
        ranked = conn.execute(
            "SELECT rowid, bm25(cold_fts, 2.0, 1.0, 1.5, 1.0) AS rank_val "
            "FROM cold_fts WHERE cold_fts MATCH ? "
            "ORDER BY rank_val ASC LIMIT ?",
            (fts_query, fetch_limit),
        ).fetchall()
        if not ranked:
            return []

        cold_ids = [int(r[0]) for r in ranked]
        placeholders = ",".join("?" for _ in cold_ids)
        meta_rows = conn.execute(
            f"""
            SELECT cold_id, collection, rel_path, sha256, doc_kind,
                   title, advisory, is_truth_source, work_unit_id, source_ref,
                   finding_id, investigation_id, citations_json
            FROM cold_docs
            WHERE cold_id IN ({placeholders})
            """,
            cold_ids,
        ).fetchall()
        by_id = {int(r[0]): r for r in meta_rows}

        hot_shas = {str(h.get("sha256", "")).upper() for h in hot_hits if h.get("sha256")}
        hits: list[dict[str, Any]] = []
        for cid_raw, rank_val in ranked:
            r = by_id.get(int(cid_raw))
            if r is None:
                continue
            sha = str(r[3]).upper()
            if sha in hot_shas:
                continue
            collection = str(r[1])
            rel_path = str(r[2])
            doc_kind = str(r[4])
            hit: dict[str, Any] = {
                "path": f"local://{collection}/{rel_path}",
                "rel_path": rel_path,
                "score": round(_bm25_to_score(float(rank_val)), 6),
                "sha256": sha,
                "title": str(r[5]),
                "doc_kind": doc_kind,
                "advisory": bool(r[6]),
                "is_truth_source": bool(r[7]),
                "tier": "cold",
            }
            if doc_kind == FEED_EVIDENCE_SCHEMA:
                hit["schema"] = FEED_EVIDENCE_SCHEMA
                hit["work_unit_id"] = str(r[8])
                hit["source_ref"] = str(r[9])
            elif doc_kind == FINDING_SCHEMA:
                hit["schema"] = FINDING_SCHEMA
                hit["finding_id"] = str(r[10])
                hit["investigation_id"] = str(r[11])
                hit["citations"] = json.loads(str(r[12]))
            hits.append(hit)
            if len(hits) >= cold_cap:
                break
        return hits
