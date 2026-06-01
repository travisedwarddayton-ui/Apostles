# Grounding Contract + Faithfulness Invariant — Design

**Status:** APPROVED 2026-06-01 — building. Decisions: D1 web-first then refuse;
D2 judge on commits+thesis, fast elsewhere; D3 Qwen-only now (keep `critical`
seam); D4 downgrade on persistent unfaithful, never commit.
**Author:** lifecycle-graph-rebuild work, 2026-06-01
**Problem owner:** the recurring hallucination class in the homework agent.

## 0. The systemic root this fixes

Every hallucination we hit — thesis inventing "digital sampling", the title op
inventing it, the coach renaming *Highway to Hell* → *Hurt Like Hell*, the coach
answering "what song?" from a coursework example (*Girl Crazy*), evidence
gathering chess — is **one failure in many places**: a generative node emitting a
confident factual assertion that is not anchored to a source of truth.

We have been fixing instances (thesis, then title, then coach, then routing).
That is whack-a-mole. The cause is architectural: **grounding and faithfulness
are applied per-node and reactively; they are not an invariant the architecture
enforces.** Every generative node is therefore an independent hallucination site.

This design makes "assert only what you can ground, and prove it" a **structural
contract** that every generative node satisfies, and a **verifiable invariant**
the system checks — runtime and offline.

## 1. Principles

1. **Source of Truth (SoT) is explicit.** A node may assert only facts that trace
   to (a) what the STUDENT said (highest authority) or (b) a RETRIEVED source
   (coursework / web). Nothing else is assertable.
2. **Grounding is one primitive, not per-node glue.** All retrieval + student-fact
   assembly happens in `gather_grounding`. No node retrieves ad hoc.
3. **Generation is constrained + tagged.** Generative output tags each factual
   span with the source id it rests on. Untagged specifics are contract
   violations.
4. **Faithfulness is enforced by the loop we already have.** The kernel's
   `generate → evaluate(gate) → refine → commit` becomes the enforcement point:
   `evaluate` includes a faithfulness check; unfaithful output is refined or
   downgraded, never committed.
5. **The invariant is verified, not hoped for.** A readiness check drives
   adversarial inputs (terse, off-corpus, false-premise) and asserts faithfulness
   — the same way `idempotent_writing` verifies convergence.
6. **Right tool per node.** Qwen-30B transforms grounded input; it is not the
   source of truth. Factual-sensitive nodes escalate (web research, or a stronger
   model) rather than fabricate.

## 2. Core data model — `app/homework/grounding.py`

```python
@dataclass(frozen=True)
class Source:
    id: str            # stable: "cw-<hash>" | "web-<hash>" | "said-<hash>" | "kw-<hash>"
    kind: str          # "coursework" | "web" | "student" | "known_work"
    title: str
    text: str          # the groundable content (chunk text / snippet / student's exact words)
    url: str = ""
    score: float = 0.0
    authority: int = 0 # student=3, coursework=2, known_work=2, web=1  (tie-break + display order)

@dataclass
class Grounding:
    query: str
    sources: list[Source]
    def student(self) -> list[Source]: ...          # kind == "student"
    def ids(self) -> set[str]: ...
    def by_id(self) -> dict[str, Source]: ...
    def context_block(self, limit_chars=2400) -> str:
        # Each source rendered as:  [ID kind] title — text…   (id is what the
        # model cites with [[s:ID]]); student sources first, labelled
        # "WHAT THE STUDENT TOLD YOU (verbatim, highest authority)".
        ...
```

`Source.id` is content-stable (md5 of url/title/words) so re-grounding dedupes
and citations are reproducible — same scheme already used by
`blocks._coursework_sources` and `lifecycle._web_source`.

## 3. The grounding contract

### 3a. Assemble the SoT — one entry point

```python
async def gather_grounding(*, email, query, student_facts: list[Source],
                           course_lms_id, assignment_lms_id,
                           want_web=True, k=6) -> Grounding:
    """The ONE place grounding is assembled. Order of authority:
       1. student_facts (passed in from the authoritative student state, §5)
       2. coursework  — retrieval.ground, cascade assignment→course→all
       3. web research — cite_finder.web_search (titles + snippets)
    Returns a Grounding with all sources tagged + scored. Replaces every ad-hoc
    `_ground(...)` / `find_citations(...)` call in the generative nodes."""
```

`_research_context` (added this session) collapses into a thin caller of this.

### 3b. Constrained generation + post-hoc check — the wrapper

```python
GROUNDING_RULE = (
  "GROUNDING CONTRACT (binding):\n"
  "• Assert ONLY facts supported by the SOURCES below. After any factual span, "
  "tag the source it rests on as [[s:ID]] using the ids shown.\n"
  "• Use the STUDENT'S exact words for their stated choices/names/titles; never "
  "rename, translate, or invent a title, technique, figure, work, or event.\n"
  "• If a fact you would need is in NO source, do NOT state it — say what is "
  "missing and ask, or choose a claim the sources DO support.\n")

async def grounded_generate(*, system: str, user: str, grounding: Grounding,
                            schema: dict | None, sensitivity: str = "normal",
                            max_tokens: int, temperature: float) -> GroundedResult:
    """Prepend GROUNDING_RULE + grounding.context_block() to the prompt, call the
    model (routed by `sensitivity`, §8), then run the faithfulness check (§4).
    Returns GroundedResult{ data, text, cited_ids, verdict }."""
```

```python
@dataclass
class GroundedResult:
    data: dict | None           # parsed JSON if schema given
    text: str                   # concatenated factual text checked
    cited_ids: set[str]         # ids referenced via [[s:ID]]
    verdict: "FaithfulnessVerdict"
```

## 4. The faithfulness invariant — `app/homework/faithfulness.py`

The invariant: **output ⊑ SoT** — every factual assertion is entailed by a
source in the grounding (or is the student's own words).

```python
@dataclass
class FaithfulnessVerdict:
    faithful: bool
    unsupported: list[str]      # spans not traceable to any source
    mode: str                   # "fast" | "judge"
    def ok(self) -> bool: return self.faithful

async def check_faithfulness(text, grounding, *, mode="fast") -> FaithfulnessVerdict:
    ...
```

Two tiers (cheap-first):

- **fast (deterministic, every turn):**
  - every `[[s:ID]]` references a real source id in `grounding.ids()` (dangling
    tag → unsupported);
  - candidate named entities in `text` (Capitalized multi-word spans, quoted
    titles) that appear in NO source text and NOT in the student's words are
    flagged. Cheap NER-lite; catches "Hurt Like Hell", "Girl Crazy", "digital
    sampling" when ungrounded.
- **judge (LLM, on commits + high-sensitivity nodes + readiness):**
  - prompt: "List every factual assertion in OUTPUT not supported by SOURCES.
    Verdict faithful|unfaithful." Content-hash cached (per the no-static-prose
    synthesis-cache pattern) so repeated identical checks are free.

### 4a. Enforcement — reuse the kernel, don't invent control flow

The lifecycle already runs every stage as
`generate → evaluate(gate) → refine(budgeted) → commit` (`stage_kernel.py`).
**Faithfulness becomes a first-class evaluate criterion:**

```
generate  → grounded_generate(...)                 # contract applied here
evaluate  → existing quality gate AND verdict.ok() # unfaithful ⇒ "weak"
refine    → regenerate with unsupported spans removed / narrowed   # budgeted
commit    → only faithful output reaches the doc / argument model
```

So the invariant is enforced by the loop that already exists. Non-kernel
generators (coach `coach_node`/`answer_node`, `operation_node`, `discuss_node`,
`mold`) get the same two-step inline: `grounded_generate` then, if
`not verdict.ok()`, one budgeted retry, else downgrade to an honest "I can't
ground X" reply. **No node ever commits unfaithful output.**

## 5. Authoritative student state (one source of the student's facts)

Today the student's facts are scattered (`coach_json.piece.topic`,
`project_json.thesis/claims`, the title, the chat). That scattering is *why* the
coach forgot the song and the title poisoned `_topic`.

Add an append-only **`said` ledger** on the doc (extends `project_json`, and
mirrored for coached docs):

```python
said: list[Source]   # [{id:"said-..", kind:"student", text:"AC/DC – Highway to Hell",
                     #   title:"chosen subject", turn:3}]
```

- **One capture path:** a small `capture_student_facts` step (or a hook on every
  turn) extracts explicit student-stated facts (their subject, choices,
  constraints) **verbatim** and appends to `said` (dedup by normalized text).
- **One read path:** `gather_grounding(student_facts=said, …)` injects them as
  the highest-authority sources for *every* node.

Result: the song named on turn 1 is in `said`; the title op, the coach, and
`answer_node` all read it; nothing re-derives or forgets it.

## 6. Paradigm ownership (kill the collision class)

Store `mode ∈ {scholarly, coached}` on the doc at mold time (derived from
`coach_spec`), not re-inferred each turn. The router reads the stored mode:
coached docs never enter scholarly stages (fixed this session — make it a stored
invariant, not a per-turn inference). This removes the lifecycle-on-coached-doc
collision as a *structural* guarantee.

## 7. Verification — extend the readiness graph

Two new critical checks in `app/ops/readiness_graph.py`, plus adversarial
fixtures:

- **`faithfulness_invariant`** — drive a doc with an OFF-CORPUS subject and terse
  real-world input (the AC/DC case), run thesis + coach turns, assert
  `check_faithfulness(mode="judge").ok()` for each reply AND that no fabricated
  proper noun appears (the deterministic flagger finds none).
- **`grounding_refuses_when_empty`** — give a generative node EMPTY grounding and
  assert it refuses / asks rather than inventing specifics.
- **Adversarial input fixtures** — terse ("acdc hwy to hell"), false-premise
  ("ACDC digital sampling"), bare assignment ("Midterm"), off-corpus subject. The
  suite must exercise these, not only clean inputs (that gap is why these bugs
  reached production).

## 8. Model routing per node (`sensitivity`)

`grounded_generate(sensitivity=...)`:
- `"normal"` — Qwen, transform grounded input (most nodes).
- `"factual"` — Qwen with strict contract + **judge**-mode faithfulness, and on
  thin grounding it MUST web-research or refuse (thesis, title, coach subject
  capture, evidence assessment).
- `"critical"` — escalate to a stronger model / interactive Claude for the
  highest-stakes synthesis (optional, behind a flag).

This is the architect/executor split applied honestly: Qwen executes on grounded
input; it is never the unbacked source of truth.

## 9. Cost & caching

- fast check: pure Python, every turn, negligible.
- judge check: one LLM call, only on commits / `factual` nodes / readiness;
  content-hash cached.
- web research: only when coursework grounding is thin (already gated).
Net added cost per interactive turn: ~0–1 extra LLM call, cached.

## 10. Rollout (incremental, mechanical per node)

1. Build `grounding.py` (Source/Grounding/gather_grounding/grounded_generate) +
   `faithfulness.py` (fast + judge). Unit-test fast checks on known fabrications.
2. Add the `said` ledger + `capture_student_facts` + read path.
3. Convert the known offenders first: `thesis`, `operation`(title),
   `coach_node`/`answer_node`. Each conversion = replace ad-hoc `_ground`+`chat_json`
   with `gather_grounding`+`grounded_generate`; add the verdict to the gate.
4. Convert the rest: `evidence`, `draft`, `situate`, `counter`, `discuss`, `mold`.
5. Add the readiness checks (§7) + adversarial fixtures. Ship when green.

Each step is independently shippable and verified by the readiness loop.

## 11. Open decisions for the architect

- **D1 — Refuse vs. web-escalate on thin grounding.** When a `factual` node can't
  ground from coursework, do we always web-research-then-cite (your earlier
  directive), or refuse/ask when even the web is thin? (Proposed: web-first, then
  refuse.)
- **D2 — Judge cost envelope.** Run the LLM judge on every `factual` turn, or only
  on commits (staged changes to the doc)? (Proposed: commits + thesis; fast-only
  elsewhere.)
- **D3 — Model routing.** Is a stronger-than-Qwen tier in scope for `critical`
  nodes, or stay Qwen-only with strict contract + judge? (Proposed: Qwen-only
  now; leave the `sensitivity="critical"` seam for later.)
- **D4 — Enforcement strictness.** On an unfaithful verdict after the budgeted
  retry: downgrade to an honest "can't ground X" (safe, may feel less proactive)
  vs. commit-with-flag (proactive, but lets a flagged assertion through).
  (Proposed: downgrade — never commit unfaithful.)
```
