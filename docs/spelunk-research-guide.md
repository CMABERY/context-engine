# Research Investigation (`Spelunk`) Workflow Guide

This guide defines the citation-enforced multi-source research workflow on top of
`context-engine`.

> Core rule: **if there are no citations, you do not have a memory.**

## 1. Read-Only Context First

Start every investigation by compiling a `research` context pack (hot + cold
admissible) via CLI or the read-only stdio MCP server:

```bash
context-engine pack --project <project> --role research \
  --task "<investigation question>" --config context-engine.yml
```

Or run the read-only stdio MCP server (zero network sockets):

```bash
context-engine mcp --config context-engine.yml
```

Default MCP tools (strictly read-only, zero corpus/ledger/index writes):
- `compile_pack` — role-scoped pack with compile-time admissibility + staleness
- `recall` — admissibility-filtered tiered recall with redacted exclusion counts
- `resolve_provenance` — digest-verified provenance lookup (`current=True` only when on-disk bytes match SHA-256)
- `audit_hot` — read-only governance audit of the Hot Tier

## 2. Capturing Cited Findings (`context-engine/finding@1`)

When an investigation produces a verified finding from external sources (GitHub,
Slack, JIRA, Notion, web docs) or local corpus artifacts:

1. **External Citation coordinates** must carry all five fields:
   - `title`: non-empty document/thread title
   - `uri`: explicit scheme (`https`, `http`, `urn`, `git`, or `file`)
   - `channel`: source system (`github`, `slack`, `jira`, `notion`, `web`, etc.)
   - `originated_at`: ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`)
   - `fetched_at`: ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`)
2. **Local Citations** carry a 64-character hex `sha256` (normalized uppercase).
3. **Explicit `admissibility`** is mandatory (`public`, `internal`, `private`, or `proprietary`).
4. **Concise shape (`TBR-5`):** keep `lede <= 240` chars and `detail <= 1,200` chars (length ceilings emit explicit warnings; missing citations are rejected with zero writes).

Opt-in cold-only MCP ingestion requires BOTH `ingest_root` configured in
`context-engine.yml` AND `--allow-cold-ingest`:

```bash
context-engine mcp --config context-engine.yml --allow-cold-ingest
```

Accepted findings land strictly beneath `ingest_root` as immutable, idempotent
`context-engine/finding@1` JSON records (`advisory=true`, `is_truth_source=false`)
with one appended Provenance Ledger row and zero writes to the Hot Tier.

## 3. Staleness & Supersession

- Any recalled Artifact or Finding whose external citation `fetched_at` exceeds
  `citation_max_age_days` (default `7` days) is flagged `stale=true` and emits an
  explicit line in the Context Pack **Risks** section containing its identifier
  and `fetched_at`. Re-verify before acting.
- When a newer revision replaces an older Artifact or Finding, use
  `supersede_record` (supersede-not-erase): the older file moves to the Cold Tier,
  the newer file carries an explicit `supersedes` edge to the older SHA-256, and
  the superseded digest stays resolvable in the Provenance Index.

## 4. Post-Use Feedback Loop

Record whether a surfaced artifact or finding helped (`useful` / `not_useful`)
plus missing-context gap notes via `record_feedback` (confined to Cold Tier
`context-engine/feedback@1` records; never mutates Hot Tier or live recall
rankings). Review accumulated signals via:

```bash
context-engine audit feedback --config context-engine.yml
```
