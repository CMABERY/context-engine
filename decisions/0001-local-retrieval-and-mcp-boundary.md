# ADR 0001: Embedded Local Retrieval and Read-Only Agent / MCP Boundary

- **Status:** Accepted (Slice 3)
- **Date:** 2026-12-10
- **Requirements:** `REQ-RET-01`..`REQ-RET-05`, `REQ-PRF-02`, `REQ-REL-02`, `REQ-REL-02A`, `REQ-REL-05`, `REQ-MNT-02`

## Context

`context-engine` originally relied exclusively on an external `qmd` CLI binary for
hot/cold recall and reindexing. That created an operational dependency gap on fresh
developer machines and Windows/Linux workstations without `qmd`, while keeping core
pack compilation, provenance, and governance logic portable.

At the same time, introducing a built-in retrieval index must not weaken core
governance invariants:

1. **Zero mandatory third-party bloat (`REQ-MNT-02`):** core runtime dependencies stay
   strictly `PyYAML>=6.0` on Python `>= 3.10`.
2. **Disposable derived indexes (`REQ-REL-05`):** corpus files and append-only
   provenance manifests remain authoritative; deleting every SQLite index file must be
   fully recoverable by rebuilding from disk.
3. **Zero-write read-only isolation (`REQ-IF-01`, `REQ-REL-02`):** read-only commands
   (`pack`, `audit`, and future stdio MCP read tools) must never create sidecar files
   (`-wal`, `-shm`, lockfiles) inside configured corpus paths while tolerating
   concurrent reindex activity (`busy_timeout >= 5000 ms`).
4. **Compile-time admissibility truth (`REQ-PCK-01`..`REQ-PCK-03`):** index rows may
   store digest-bound metadata, but live pack compilation always resolves contained file
   paths and re-reads file bytes for SHA-256 and admissibility enforcement.

## Decision

1. **Adapter boundary (`adapters/base.py`):** define a lightweight `RecallAdapter`
   protocol (`collection_roots`, `probe`, `recall`, `reindex`) selected via
   `EngineConfig.recall.backend` (`"qmd"` default for backward compatibility, or
   `"local_sqlite"`).
2. **Built-in SQLite FTS5 backend (`adapters/local_sqlite.py`):**
   - Uses Python stdlib `sqlite3` with FTS5 (`porter unicode61`) to index:
     - **Hot Tier** artifacts at fence-aware H2/H3 section granularity along with
       frontmatter `aliases` and typed `links` (`related`, `supersedes`, `derived_from`).
     - **Cold Tier** Markdown documents and `context-engine/feed-evidence@1` JSON
       records (preserving `sha256`, `advisory=True`, `is_truth_source=False`).
   - Rebuilds atomically into a temp file in the target directory (with SQLite magic
     header verification on pre-existing non-empty files and temp cleanup on error),
     flushes and exits WAL before atomic replacement, and opens read connections with
     `mode=ro` + `PRAGMA query_only=ON` + `PRAGMA busy_timeout=5000` so read-only
     commands create zero new files.
   - Supports optional dense semantic + lexical hybrid Reciprocal Rank Fusion (RRF)
     over the union of lexical and dense cosine candidates when `semantic_enabled=True`
     (isolating `fastembed` / `sqlite-vec` inside the optional `[embeddings]` extra).
3. **Domain preference scoring (`REQ-RET-05`):** apply a configurable
   `prefer_domain_boost >= 1.0` (default `1.15`) multiplier to hot hits in
   `PackRequest.prefer_domains` without dropping cross-domain hits.
4. **Exclusive corpus lock (`REQ-REL-02A`):** serialize mutating `cadence --apply` /
   `baseline --apply` runs via a cross-platform non-blocking exclusive lock file
   (`utils/locks.py`) under `manifests_dir` (never touched on dry-run).
5. **Agent / MCP boundary (foundation for Slice 4):** local recall and pack compilation
   expose strictly read-only operations over local stdio with zero network sockets;
   any future write-back remains cold-only, opt-in, and provenance-logged.

## Consequences

- Operators and CI environments gain standalone hot + cold recall with zero external
  CLI binaries and sub-250 ms P95 lexical latency over 1,000-artifact corpora.
- Existing `qmd` configs and injected-runner callers remain unchanged (`ASM-2`).
- Semantic embeddings remain optional and never pull native/ML wheels into core installs.
