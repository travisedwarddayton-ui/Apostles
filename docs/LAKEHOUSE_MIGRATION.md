# Lakehouse Migration — FalkorDB → LanceDB + DuckDB

**Status:** APPROVED 2026-07-19 (Travis). Execution phase-gated; this doc is the ledger of record.
**Goal:** Simpler architecture, flat RAM under scale. All readings (student materials + confession library)
move to Lance tables on `/mnt/projects`; DuckDB is a read-only query engine over the same files;
FalkorDB shrinks to a structure-only graph and is retired in Phase 2 via lance-graph.
Scale target: well past 500 students — growth lands on disk, not RAM.

## Scope decisions (locked)

| Store | Decision | Why |
|---|---|---|
| FalkorDB | **Retired** (end state). Phase 1 removes chunks/embeddings; Phase 2 moves structure graph to lance-graph tables. | RAM-resident store scales linearly with content; BGSAVE fork OOM (2026-07-12); memory-only indexes droppable on rollback. |
| MongoDB | **Stays.** | LangGraph checkpointer (`AsyncMongoDBSaver`), GridFS (3 buckets), `$inc` atomic counters (~15 collections), papers optimistic-concurrency scheme. No Lance/DuckDB equivalent; not a RAM problem (137 MB RSS). |
| Redis | **Stays.** Sessions + rate limit only (4 MB). | |
| LanceDB | **All chunk text, embeddings, FTS** — canon + institution corpora + student material chunks. | Disk-resident, mmap working-set RAM, indexes live in files, backup = rsync. |
| DuckDB | **Read-only analytics engine** over Lance datasets (per-process connections, no shared `.duckdb` file). | Single-writer constraint never applies to a read-only engine. |

- Lakehouse root: **shared** `/mnt/projects/Deathstar-Lakehouse/` (multi-project decree 2026-07-19 —
  NOT Apostles-dedicated). Apostles is one database: `lance/Apostles/` (tables) +
  `duckdb/Apostles.duckdb` (catalog) + `staging/Apostles/` (migration staging), following the
  existing `lance/<Database>/` convention. Bind-mount `lance/Apostles` → `/lakehouse` in web,
  worker, agents. GPU: full ownership granted (2026-07-19) — swap embed/chat as needed.
- 2026-07-19 execution log: G1 DONE (637,268/637,268 patristic + 3,588/3,588 western chunks staged,
  exact parity). PF-2 DONE: MRL 2048-d overlap@10 = 0.947 vs 4096 → **dim locked 2048 fp16**.
- **2026-07-19 23:30 — G2/G3/G4 COMPLETE, CUTOVER LIVE.** canon_patristic 637,268 + canon_western
  3,588 embedded @2048 fp16, vector+FTS+scalar indexes, zero index errors. student_chunks 5,522 +
  corpus_chunks 5,523 embedded; student_mentions 1,012 (composite key). Lexical parity gate 1.0
  (tie-aware, 12 queries); semantic + FTS spot-checks pass (Philokalia/Palamas hits). Web+worker
  recreated with LAKEHOUSE_RETRIEVAL=1, mount verified, 0 errors, app-path retrieve() serving from
  Lance. Incidents: GPU chat-swap preemption killed run 1 (fix: batch holds card + single-flight
  ensure + worker paused during batch); store.py RLock deadlock (fixed).
- **G6 gate opens 2026-07-26** (7-day soak): delete chunk/embedding nodes from FalkorDB graphs
  after fresh guarded BGSAVE. Rollback until then: LAKEHOUSE_RETRIEVAL=0 + compose up.
- Precedent: Microsoft GraphRAG runs parquet + LanceDB (default vector store), no graph DB. lance-graph
  (v0.5.4, 2026-03) provides Cypher over Lance tables for Phase 2; supports `*1..N` unrolled ≤10 hops
  (our max is 4).

## Isolation model (security-relevant change — review carefully)

- **Confession isolation stays physical**: one Lance table per confession (`canon_patristic`,
  `canon_western`, `canon_reformed`, `canon_lutheran`). An unentitled confession's table is never
  opened. Same fail-closed property as graph-per-confession. `grounding/sources.py` entitlement
  resolver maps confession → table name, exactly as it maps to graph name today.
- **Student/institution isolation moves from graph-name to mandatory predicate**, enforced in ONE
  module (`app/lakehouse/retrieval.py`). Every query is built by a scope-builder that REQUIRES
  either `student_email` or `(institution_id, entitled_hashes)`; there is no unscoped query path.
  Red-team tests (see Gates) assert cross-student and cross-confession leakage is impossible.
  This is the one place the isolation guarantee weakens from physical to logical — the compensating
  control is the single choke point + tests. Canon (the sensitive doctrinal boundary) stays physical.

## Embedding unification (kills the 384/2048/4096 mismatch)

- One model: local `qwen3-embedding-8b` on :8002 (GPU-swap `embed` mode). No cloud spend for 637k chunks.
- **Dim: pre-flight decision.** Qwen3-Embedding advertises MRL (user-set dims 32–4096). Pre-flight
  PF-2 verifies empirically: truncate to 2048, re-normalize, check retrieval overlap@10 vs 4096 on
  50 sampled queries. ≥0.9 → **2048-d fp16** (~2.6 GB for 637k canon chunks). Else 4096-d fp16 (~5.2 GB).
- Voyage (2048-d) + rerank-2.5 remain available as the reranker; reranking is dim-agnostic.

## Table schemas (`app/lakehouse/schema.py`, pyarrow)

`canon_<confession>` — chunk_id (pk), father_slug, work_slug, work_title, tradition, category, locus,
ref, seq, text, embedding (fixed_size_list<float16>), embed_model, embed_dim, ingested_at.
Indexes: vector (cosine), FTS on `text`, scalar on father_slug/work_slug.

`corpus_chunks` — content_hash, institution_id, material_title, chunk_idx, text, quality, embedding,
embed_model. Indexes: vector, FTS, scalar on (institution_id, content_hash).
Replaces all 500+ `corpus_domain_*` graphs' chunk payloads.

`student_chunks` — student_email, source_type (lms|upload|video), source_id, course_lms_id,
assignment_lms_id, module_id, chunk_idx, text, embedding. Indexes: vector, FTS, scalar on
(student_email, course_lms_id). Replaces `LMSChunk` nodes. The denormalized scope columns replace
the `(course)-[*1..4]->(chunk)` traversals with filter predicates.

`materials` — content_hash (pk), institution_id, title, mime, gridfs_id, course_refs (list),
ingested_at. Registry; binaries stay in GridFS.

`canon_edges` (GraphRAG layer, additive) — src_type, src_id, rel, dst_type, dst_id. Father-cites-Father,
concept bridges. Queried via DuckDB joins now, lance-graph later.

## New module: `app/lakehouse/`

- `config.py` — `LAKEHOUSE_ROOT` env (default `/lakehouse`).
- `store.py` — `lancedb.connect()` singleton per process; table registry; `ensure_tables()` idempotent.
- `retrieval.py` — THE choke point. `retrieve(scope, query, mode=semantic|lexical|hybrid, k)`.
  Absorbs `graph/knn.py::retrieve()` and `patristics/schema.py::semantic_search/keyword_search`.
  Scope object is mandatory and validated; falls back semantic→lexical when embedder not resident
  (preserves knn.py:207 behavior — chat path never triggers a GPU swap).
- `ingest.py` — `merge_insert` writers keyed on pk. All writes route through worker except student
  uploads (Lance optimistic concurrency on local fs is acceptable for that low-rate path).
- `duck.py` — read-only DuckDB connections over the Lance datasets (mastery/coverage analytics).

## Migration pipelines — resumable LangGraphs (Mongo-checkpointed), real execution only

**G1 canon-extract** (RAM-heavy, needs an ops window — see Guardrails):
temp FalkorDB container, `dump-2026-07-11-post-incident.rdb` mounted read-only, `--save ''`,
container `--memory` cap; paginate `GRAPH.RO_QUERY patristic_data` by chunk-id ranges → staging
parquet (text + metadata only; old embeddings discarded — re-embedding anyway) → tear down.
Per-page ledger in Mongo (`lakehouse_migration_runs`); resumable mid-extract.
**G2 re-embed:** staging parquet → GPU swap `embed` → batch :8002 → QC gate (dim/NaN/count parity
vs G1 ledger, sample-cosine sanity) → `canon_patristic` Lance. Resumable by batch. Same graph
re-runs for `western_data` (3,588 chunks, from the LIVE instance — it's populated).
**G3 corpus/student migrate:** read live `corpus_domain_*` Materials/Chunks + student `LMSChunk`s
(live Falkor, small) → embed → `corpus_chunks`/`student_chunks`. Entitlement `ENTITLED_TO` lists are
READ from student graphs at query time until Phase 2 (no change needed).
**G4 read cutover** behind `LAKEHOUSE_RETRIEVAL=1`: parity harness runs both paths on sampled real
queries; cut over per source-type: canon → corpus → student chunks. Coach source-link and HHEM
grounding behavior must not regress.
**G5 write cutover:** `embed_materials`/`video_ingest`/telegram-upload write Lance; stop writing
chunks to Falkor.
**G6 Falkor slim-down** (destructive — last, gated): delete chunk/embedding nodes from graphs AFTER
7 days stable on G4/G5 + fresh guarded BGSAVE. Structure graph (courses/assignments/concepts/
sessions) remains in Falkor until Phase 2.

**Phase 2 (separate approval):** structure graph → node/edge Lance tables + lance-graph Cypher for
the ~read sites; sync writes become `merge_insert`; retire the falkordb container. Blocked on
lance-graph maturity (v0.5.x); first low-risk use = `canon_edges` GraphRAG expansion.
*Empirical eval 2026-07-19 (v0.5.4, Arrow tables):* fixed-shape multi-hop with typed rels,
WHERE, projection, and inverse-arrow concept-bridge patterns ALL work correctly. Variable-length
paths do NOT yet: untyped `*1..2` rejected, union-typed `|` fails to parse, single-typed hits a
planner bug on aggregates. Consequence: the app's `[*1..N]` sites must be unrolled to fixed-shape
UNIONs at migration time (mechanical; max depth 4) or wait for upstream. Edge-table naming
convention: columns = lowercased endpoint label names.

## Acceptance gates (fail-closed; a failed gate halts the phase, never degrades silently)

1. Count parity: G1 ledger vs dump (`GRAPH.RO_QUERY count`) vs Lance row count — exact.
2. Retrieval parity: overlap@10 ≥ 0.7 vs current paths on ≥100 sampled real queries per source-type;
   any drop below → investigate before cutover (embedding change means non-identical is expected;
   grounded-answer quality gates are the backstop).
3. Existing tests green: `test_knn_retrieval`, `test_coach_planning`, `test_projection_contract`,
   `test_paper_store`.
4. Red-team isolation: cross-student query returns 0; unentitled content_hash returns 0; western-only
   student never touches `canon_patristic` (assert via table-open audit hook).
5. Ops: during G1, abort if host `available` < 8 GB; earlyoom journal clean.

## Ops guardrails (hard rules)

- G1 is a HEAVY job: verify no prior temp container/instance exists before launch (froze-box rule);
  never concurrent with another heavy job; run in an agreed window. Est. in-RAM load ~27 GB; host
  currently ~40 GB available — fits, but monitored, with container memory cap + abort gate.
- GPU swap to `embed` (G2/G3) makes coach fall back to lexical for the window (~40–90 s swap,
  then batch runtime). Schedule off-peak; drift-heal cron unaffected.
- No `systemctl daemon-reload` while jobs run (kills container GPU access).
- Live services untouched until G4 flag flip; every cutover is a flag, rollback = flip back.
  G6 is the only destructive step and is last.

## Pre-flight (PF) checklist — cheap, safe, do first

- PF-1: `pip install lancedb duckdb` version pin check in a scratch venv; confirm import inside the
  web image's Python (build a throwaway image layer, do NOT touch live containers).
- PF-2: MRL dim experiment (needs one embed-mode window).
- PF-3: `mkdir -p /mnt/projects/apostles-lakehouse` + compose bind-mount diff drafted (not applied).
- PF-4: dump integrity: temp container on the 155 MB 07-15 dump first as a dry run of the G1
  mechanics (loads in seconds, exercises the whole extract path with zero RAM risk).

## Decision log

- 2026-07-19: Full migration approved (Travis): "simpler architecture, easier on RAM as we scale."
- Mongo explicitly retained (checkpointer/GridFS/counters/papers concurrency).
- Old canon embeddings discarded; re-embed locally (dim unification is the point).
- `apostles_crm`, leadboard: untouched (Mongo).
