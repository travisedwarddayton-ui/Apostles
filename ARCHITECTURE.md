# Dio Homework Lifecycle — Architecture

A complete logic flow of the homework writing system: all LangGraphs, all nodes,
all edges, all branch conditions. Traced from the running code (no shortcuts).

There are **5 distinct LangGraphs**, and which one runs depends on the entry point.

---

## 0. Orchestration — which graph runs when

```
Browser action            API endpoint                      Graph invoked
──────────────            ────────────                      ─────────────
open a doc (first time) → POST /homework/doc (+ /mold)     → MOLD graph        (§1)
send a chat message     → POST /homework/doc/{id}/chat     → LIFECYCLE graph,  (§2)
                                                              mode="turn"
"draft the whole paper" → POST /homework/doc/{id}/draft    → LIFECYCLE graph,  (§2)
                                                              mode="auto"
"step" one stage        → (step endpoint)                  → LIFECYCLE graph,
                                                              mode="step"
(inside a coached turn) → run_coach()                      → COACH sub-graph   (§3)
(inside coach capture)  → enrich_answer()                  → ENRICH sub-graph  (§4)
(each scholarly stage)  → build_stage_kernel()             → KERNEL sub-graph  (§5)
```

**The single most important fact about current state:** because `coaching_spec_for`
always returns an analytical spec, **every chat turn is "coached"** → in
`mode="turn"` the router only ever goes to `coach` / `operation` / `discuss`. **The
scholarly stage machinery (thesis→argument→evidence→…→integrity) never runs during
chat.** It runs only in `mode="auto"`/`"step"` (the "draft the whole paper" path),
where there is no coach_spec. So there are effectively **two live engines**: the
*coach accretion* engine (chat) and the *scholarly lifecycle* engine (auto-draft).

---

## 1. MOLD graph — runs once when a doc is opened (`mold_graph.py`)

State: `MoldState`. Builds the "framework" + opening message.

```
START → load_requirements → analyze ─┬─(has_material)─→ retrieve → mold → render → END
                                     └─(no material)──────────────→ mold → render → END
```

| Node | What it does |
|---|---|
| **load_requirements** | Pulls the assignment's instructions/criteria from the graph. |
| **analyze** | LLM extracts `deliverable_type` (e.g. "analytical essay"; default "academic paper") + acceptance criteria. Sets `has_material`. |
| `_route_after_analyze` | `"retrieve"` if `has_material` else `"mold"`. |
| **retrieve** | Grounding: pulls a course-material context block for the framework. |
| **mold** | LLM builds the `framework` (the paper's shape) + an `opening_message`. |
| **render** | Produces `skeleton_blocks` (initial doc scaffold). |

Output: `{framework, opening_message, skeleton_blocks}`, persisted on the doc.
**Note:** the mold does **not** build the coach_spec — that is derived later, per
chat turn, by `coaching_spec_for` (§2a).

---

## 2. LIFECYCLE macro graph — the spine (`lifecycle_graph.py`)

State: `LifecycleState`. Persists the **argument model** (`project_model.py`, §6).

```
START → load ─┬─(mode==turn)──→ route ──────────────┐
              └─(auto/step)───→ _dispatch_load ──────┤
                                                     ▼
                                              ┌──  _dispatch  ──┐   (conditional fan-out)
                                              │                 │
   interpret · thesis · argument · evidence · structure · draft · counter ·
   situate · coherence · citations · integrity   (each = a STAGE KERNEL, §5)
   operation · discuss · coach                   (util nodes)
                                              │                 │
                       every one of the above ─┴──→ _dispatch ──┘  (loops back in)
                                                     │
                                            (done / budget / stall / turn-complete)
                                                     ▼
                                                  assess → END
```

### 2a. Before the graph (in the API, per chat turn)

```
coach_spec   = await coaching_spec_for(deliverable_type, course, …)   # ALWAYS analytical now
question     = last coach message;  conversation = last ~6 turns      # for predictive suggestions
result       = await run_scholarly_turn(mode="turn", coach_spec=…, …)
```

### 2b. `load_node`

Loads the persisted `project` (argument model) from `d.project_json`. Resets
`advanced=0, stall=0`. Records `last_sig` (a signature of the project for stall
detection).

### 2c. Branch out of `load`

`lambda s: "route" if mode=="turn" else "dispatch"`.
- **turn** → `route` node.
- **auto/step** → `_dispatch_load` (a no-op marker that immediately runs `_dispatch`).

### 2d. `route_node` (turn mode only — the router)

1. If `suppress_commit` → `move="discuss"` (chat-only, no doc change).
2. **If `coach_spec` present (always true now):** LLM classifies the message into
   `coach` | `operation`. Default = `coach`. → returns that move. *The scholarly
   stages are unreachable here.*
3. *(Dormant non-coached branch:)* LLM classifies into
   `advance | draft | operation | discuss | <specific stage>`; `advance` resolves
   to `first_incomplete_stage(project)`.

### 2e. `_dispatch` (the conditional-edge function every node funnels back into)

The loop controller. Reads `mode`:
- **turn:** if `advanced >= 1` → `assess` (one move per turn, then stop). Else → the routed `move`.
- **step:** if `advanced >= 1` → `assess`. Else → `target_stage` or `first_incomplete_stage`.
- **auto:** terminate to `assess` if `advanced >= budget` **OR** `stall >= _MAX_STALL`
  **OR** `first_incomplete_stage == None` (true fixed point). Otherwise →
  `first_incomplete_stage` (walk the lifecycle).

Every stage node, after running, calls `_progress` (increments `advanced`; sets
`stall` if the project signature did not change) and returns to `_dispatch`.

### 2f. The nodes `_dispatch` can target

- **11 scholarly stages** (`interpret` + the 10 in `_STAGE_KERNELS`) — each a **stage kernel** (§5).
- **3 util nodes:** `operation` (set title/style/sections), `discuss` (grounded Q&A, no doc change), `coach` (delegates to the COACH sub-graph, §3).
- **assess** (terminal).

### 2g. `coach_node` (the bridge to §3)

```
res = await run_coach(spec=coach_spec, message, history, coach_state, …)   # runs the COACH sub-graph
→ reply, coursework_sources, coach_state_out, staged_commit (auto_apply live mirror)
advanced += 1  → back to _dispatch → (advanced>=1) → assess
```

### 2h. `assess_node` (terminal, always)

- `turns += 1`; recomputes `next_moves(project)`; **saves project** to the doc.
- In turn mode for build moves, appends a guided "lead" question (`_guide_lead`)
  so the turn always ends asking the next brick. (coach/operation/discuss lead
  themselves.)
- → END. `_run` returns `{reply, staged_commit, staged_commits, coach_state, project, move, trace}`.

---

## 3. COACH sub-graph — the live chat engine (`deliverable_coach.py`)

State: `CoachState`. This is what actually runs on every chat turn today.

```
START → orient → interpret ─┬─(intent==answer)────→ do_coach   → END
                            ├─(intent==ask)───────→ answer     → END
                            └─(intent==assemble OR
                               no current facet)──→ synthesize → END
```

| Node | Logic |
|---|---|
| **orient** | Loads/creates coach state; `_reconcile_dimensions` migrates saved facets to the current analytical spec (legacy `captured`→`done`); `current = _first_open(dims)` (first not-`done` facet); grounds (RAG) on `topic + current facet hint` → `cw_excerpt`. |
| **interpret** | LLM classifies the message → `intent ∈ {answer, ask, assemble}` + `depth ∈ {0,1,2}`. Default `answer`. |
| `_route` | `assemble` or no current facet → `synthesize`; `ask` → `answer`; else → `do_coach`. |
| **do_coach** | **CONTINUOUS ACCRETION** (the core). LLM judge returns `{move_on, student_words, topic, reply}`. Then: `student_words = _accumulate(old, new)` (paragraph grows); `captured=True`; **`enrich_answer(...)`** (§4) re-crafts the facet's paragraph grounded + connected to prior facets; on `move_on OR depth≥1` mark facet `done`; rebuild the whole doc via `_live_blocks` and stage it `{auto_apply:True, replace_all:True}` (the page grows every turn); auto-title from topic once. |
| **answer** | Grounded Q&A about the deliverable from the student's own words — reply only, no doc change. |
| **synthesize** | Explicit "assemble it": gate refuses if < ~60% of facets have content (keeps guiding to the next facet); else LLM assembles all captured facets into final blocks. |

Back in the API, the coach's `staged_commit` (with `auto_apply`) is materialized
immediately via `_commit_to_doc(replace_all=True)` → an immutable doc version
(§7) → `applied` returned → page re-renders.

---

## 4. ENRICH sub-graph — facet → faithful paragraph (`enrich_graph.py`)

State: `EnrichState`. Called by `do_coach` for each captured facet. A **kernel** topology:

```
START → retrieve → enrich → evaluate ─┬─(strong / budget spent)──→ commit → END
                              ▲       └─(weak & budget left)─────→ refine ─┐
                              └───────────────────────────────────────────┘
```

| Node | Logic |
|---|---|
| **retrieve** | `gather_grounding` (sources + course vocabulary) + style profile; folds the student's own text in as ground-truth. |
| **enrich** | LLM crafts the NEXT paragraph (~4–7 sentences): opens by connecting to prior prose, advances one continuous line of thought, in the student's voice, course-vocabulary-matched. |
| **evaluate** (`_gate`) | **Hard gates:** faithfulness (no fabricated facts) + fidelity (did not drift from the student's point). **Soft:** vocab match. Verdict `strong\|weak` + findings. |
| **refine** | Repairs using findings (budgeted loop). |
| **commit** | Returns the enriched paragraph; **D4 downgrade-never-commit** — if it cannot stay faithful, falls back to the student's raw words. |

---

## 5. STAGE KERNEL — the reusable deliberation loop (`stage_kernel.py`)

State: `KernelState`. Every scholarly stage (§2f) is an instance. **Runs only in
auto/step mode.**

```
START → generate → evaluate ─┬─ strong ─────────────────→ commit → END
                             ├─ weak & round < max_rounds → refine → evaluate  (loop)
                             └─ weak & budget spent ──────→ commit → END  (best-effort)
```

- **generate** — propose the stage's artifact. (If the stage is already converged,
  generate is a no-op and `evaluate` short-circuits to `strong`.)
- **evaluate** — the GATE: `verdict ∈ {strong, weak}` + concrete findings.
- **refine** — repair using findings; `round += 1`; bounded by `max_rounds` (default 2).
- **commit** — apply the **merge-keyed, idempotent** mutation to the argument
  model + produce reply/staged_commit.

### 5a. The 11 stages (order, exit criterion, does it write prose?)

From `LIFECYCLE` + `stage_complete` (§6):

| # | Stage | Exit criterion (`stage_complete`) | Writes prose? |
|---|---|---|---|
| 1 | interpret | `research_question` set | no |
| 2 | thesis | `thesis` set | **yes (staged commit)** |
| 3 | argument | `claims` non-empty | no |
| 4 | evidence | every claim ≥2 mapped sources, or `evidence_exhausted` | no |
| 5 | structure | `section_plan` non-empty | no |
| 6 | **draft** | plan exists ∧ every section `drafted` | **yes (per-section commits; fan-out in auto)** |
| 7 | counter | some counterargument `addressed` | no |
| 8 | situate | `conversation` (the gap) set | no |
| 9 | coherence | review pass: done once run; else no orphan claims/unresolved critiques | no |
| 10 | citations | every claim cited, or exhausted | no |
| 11 | integrity | review pass (fail-closed): done once run | no |

So in **auto** mode the paper's prose appears at **thesis** and **draft**; the
others build the internal argument model.

---

## 6. The argument model — persisted state (`project_model.py`)

`empty_project()` fields: `research_question, thesis, significance, claims[],
evidence[], counterarguments[], conversation, section_plan[], critique_log[],
next_moves[], stage, stages_done[], turns`.

- **Merge-keyed mutations** (`merge_claims/evidence/sections/unique`): re-running a
  stage **converges to a fixed point** (idempotent) — the property that makes the
  whole thing resumable for 10k students.
- **Convergence predicates** (`stage_complete`, `evidence_satisfied`,
  `first_incomplete_stage`): decide which stage still has work.
  `first_incomplete_stage == None` ⇒ true fixed point ⇒ auto-mode terminates.
- **`mark_done`**: review stages (coherence/integrity) count done once run (they
  report gaps, do not loop); others only when their criterion actually holds.
- Persistence: `load_project` / `save_project` on `d.project_json`.

---

## 7. Cross-cutting layers (invoked by the graphs)

- **Grounding contract** (`grounding.py`): `gather_grounding` → sources + course
  vocabulary + the student's own words as highest-authority; `context_block()` for
  prompts; `strip_stags` cleans leaked tags.
- **Faithfulness invariant** (`faithfulness.py`): `output ⊑ Source-of-Truth`. Fast
  deterministic check (dangling tags + quoted titles) always; LLM judge on
  commits/thesis (flags only fabricated *concrete* facts, never the analytical
  thesis). Enforcement is **downgrade-never-commit (D4)**.
- **Immutable doc store** (`doc_store.py`): every change → an append-only binary
  version in Mongo (`append_version`); head = cache on the graph node; revert is
  non-destructive. Coach `auto_apply` commits route through here.
- **Predictive suggestions** (`predict.py`): not a graph — the chat "Tab"
  suggestion. Per-assignment grounding cache + pre-warm; reply/continuation modes;
  assertive posture; faithfulness-gated.

---

## Summary of current state

1. **Chat = COACH engine.** Every turn:
   `lifecycle.load → route(coach) → coach_node → run_coach → orient→interpret→do_coach → (enrich each facet) → auto_apply live mirror → assess`.
   Continuous accretion; one new connected paragraph per facet.
2. **Auto-draft = SCHOLARLY engine.**
   `lifecycle.load → dispatch loops first_incomplete_stage → each stage kernel (generate→evaluate→refine→commit) → assess`.
   Prose at thesis + draft.
3. The **scholarly stage kernels are dormant in chat** because everything is
   coach-routed now.
4. There is **no modality detection** anywhere — `deliverable_type` is a label,
   never a branch; both engines assume prose (so e.g. math homework is not
   detected or specially handled).
