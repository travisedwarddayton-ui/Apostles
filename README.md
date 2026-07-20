# Apostles

An AI student-life platform for Christian higher education. Apostles consolidates a student's
coursework (LMS sync, syllabi, deadlines, grades), email, and calendar into one agentic
interface, and pairs it with **Barnabas** — an encouraging, Socratic study coach grounded in
the student's actual course material and, where the institution's confession entitles it, the
classical Christian canon (Philokalia, Summa, and related corpora).

Two principles shape everything below:

- **Agentic, not rules-based.** Every intelligent decision — priority, urgency, remediation —
  is made by an LLM reasoning over the student's graph, never by hardcoded date math.
- **Coaching, not ghost-writing.** Barnabas never produces paper prose for a student. The
  writing surfaces are Socratic: questions, structure, and source links only.

## Architecture

```mermaid
flowchart TB
    subgraph Clients
        UI["Web dashboard<br/>(Jinja2, server-rendered)"]
        TG["Telegram<br/>(per-student space)"]
    end

    subgraph Core["web — FastAPI (Python 3.12)"]
        ROUTERS["~30 routers<br/>auth · sync · coach · homework · today ·<br/>courses · library · paper · quizlets · mastery"]
        SHIM["Anthropic→OpenAI shim<br/>/anthropic-shim"]
        GRAPHS["~24 LangGraph pipelines<br/>post_auth · course_sync · syllabus ·<br/>study_coach · view composers"]
    end

    subgraph AgentsSvc["agents — Node.js/TypeScript :3100"]
        A8["8 agents<br/>assistant · email · lms · calendar ·<br/>study-coach · notification · syllabus · campus"]
        LOGIN["login-graph (SSO)<br/>course-graph (LMS crawl)"]
    end

    subgraph Automation["Browser automation"]
        OC["OpenClaw gateway"]
        CHR["Headless Chromium (CDP)"]
    end

    subgraph Data["Data layer"]
        FDB["FalkorDB<br/>one graph per student +<br/>one canon graph per confession"]
        MONGO["MongoDB (db: dio)<br/>identity · tokens · checkpoints ·<br/>paper versions · tombstones"]
        LAKE["Lakehouse (LanceDB + DuckDB)<br/>chunks · corpus · mentions"]
        REDIS["Redis<br/>sessions · rate limits"]
    end

    subgraph ML["Model tier (all local)"]
        QWEN["Qwen LLM<br/>OpenAI-compatible server on host"]
        VOY["Voyage embeddings<br/>voyage-3-large 2048d + rerank-2.5"]
        HHEM["HHEM faithfulness gate<br/>:8012 (shared GPU resident)"]
        KROKI["Kroki<br/>PlantUML/C4 → SVG (CPU)"]
    end

    UI --> ROUTERS
    TG --> ROUTERS
    ROUTERS --> GRAPHS
    ROUTERS -->|/api/chat| A8
    A8 -->|Anthropic SDK| SHIM --> QWEN
    A8 --> LOGIN --> OC --> CHR
    A8 -->|tools| FDB
    A8 -->|tools| MONGO
    GRAPHS --> QWEN
    GRAPHS --> VOY
    GRAPHS --> FDB
    GRAPHS --> MONGO
    GRAPHS --> LAKE
    GRAPHS -->|coach prose| HHEM
    ROUTERS --> REDIS
    ROUTERS --> KROKI

    WORKER["worker — 15-min sync loop<br/>email/calendar sync · mining ·<br/>golden record · briefing cache"] --> GRAPHS
```

### Services (docker compose)

| Service | Role |
|---|---|
| `web` | FastAPI app — all routers, LangGraph pipelines, lifespan daemons (grade/agency/scheduler loops). Host port 8080. |
| `worker` | Background 15-minute loop: email/calendar sync → entity mining → golden record → agent briefing cache. |
| `agents` | Node.js/TypeScript multi-agent service (`open-multi-agent`), port 3100. |
| `openclaw` + `chromium` | Headless browser automation for portal/SSO login and LMS crawling when API access isn't available. |
| `falkordb` | Graph store — physically isolated graph per student, plus shared canon graphs per confession. |
| `mongodb` | Registry — student identity, OAuth tokens, LangGraph checkpoints, append-only paper versions, idempotency tombstones. |
| `redis` | Sessions and portal-login rate limiting. |
| `hhem-gate` | Shared GPU resident scoring coach prose for faithfulness before it reaches a student. |
| `kroki` | Self-hosted diagram renderer (concept diagrams: PlantUML/C4 → SVG). |

### Data layer

- **FalkorDB — student-as-root, physically isolated.** Each student gets their own graph
  (`student_<email>`); every query additionally filters by `student_email`. There are no
  cross-student queries, by construction.
- **Confessional isolation (architectural decision).** Confessional canon lives in one shared
  graph *per confession* (e.g. `patristic_data`, `western_data`) — embedded once, never copied
  per institution. Private coursework lives in one graph *per institution*. An institution is a
  pointer `{confession → entitled canon graphs, coursework graph}`; a fail-closed resolver hands
  the coach only the graph names the student's institution entitles, so cross-confession leakage
  is impossible — an unentitled graph is never even named in a query. Unknown institution →
  coursework + Scripture only.
- **MongoDB (`dio`)** is the system of record for identity and workflow state; papers are stored
  as append-only versions.
- **Lakehouse (LanceDB + DuckDB).** Chunk/embedding retrieval reads from LanceDB; LMS sync
  dual-writes chunks, corpus, and concept mentions (migration in progress — see
  `docs/LAKEHOUSE_MIGRATION.md`).
- **Embeddings:** Voyage `voyage-3-large` (2048d) with `rerank-2.5` reranking.

### Model tier — local-first

All inference is local by default. The Python side calls a local Qwen model through an
OpenAI-compatible server (`app/qwen.py`). The TypeScript agents use the Anthropic SDK unchanged
and are pointed at the **Anthropic→OpenAI shim** (`app/api/anthropic_shim.py`) via
`ANTHROPIC_BASE_URL` — one env var flips the entire agent tier between local Qwen and hosted
Claude with zero code changes. Coach prose passes an **HHEM faithfulness gate** before display:
claims that can't be supported by retrieved sources don't ship.

### Pipelines

~24 LangGraph graphs. Write pipelines run with a Mongo checkpointer (resumable); read-only view
composers deliberately drop it and cache Qwen synthesis by content hash.

1. **Login** — OAuth (Google/Microsoft) or portal credentials via the deterministic SSO
   login-graph (Entra/Okta/Duo) driving OpenClaw.
2. **`post_auth_graph`** fans out: profile / calendar / email / course sync → syllabus detection
   → per-course enrichment (`course_sync_graph`: fetch → chunk → Voyage embed → Qwen concept
   extraction) → syllabus calendar + resource pipelines → study coach.
3. **Worker loop** (15 min): sync → mining (entity extraction → golden record) → alerts →
   briefing cached on the Student node. A 6-hour drift-heal pass re-syncs all students.
4. **Dashboard** reads composed views (today / week / courses / reports) — all prose is
   Qwen-synthesized at read time, never static templates.

### Channels

The web dashboard is server-rendered. Telegram is a first-class chat-native channel: each
student can mint a dedicated Telegram space, and the webhook (`app/api/telegram_webhook.py`)
routes conversation through the same gated coach brain as the web UI.

### Hard constraints

- Scripture is quoted verbatim from a licensed Bible API, always cited — never from model weights.
- Emails never open externally; in-app reader only. Calendar writes are additive-only.
- The study scheduler regenerates only `source:'auto'` blocks; manual blocks, formation blocks,
  and the student's Sabbath day are constraints, not gaps to fill.
- Formation data is excluded from analytics, invisible to the institution, and deletable by the
  student in one action.
- Schema changes are three-layer (Pydantic model + migration + enforcer) before any agent may
  use a field. No agent-to-agent direct calls — coordination through shared tools.

### Repository layout

```
app/            FastAPI service
├── api/        ~30 routers (coach, homework, today, paper, library, telegram_webhook, …)
├── sync/       post_auth_graph, course_sync_graph, syllabus pipelines, scheduler, worker
├── mining/     email miner → golden record → alerts → briefing
├── graph/      Voyage embedder, reranker, projection contract, semantic search
├── lakehouse/  LanceDB/DuckDB store, writer, retrieval
├── schema/     Pydantic models + migrations + enforcer (three-layer governance)
└── templates/  server-rendered UI
agents/src/     TS agent service: 8 agents, tools, login-graph, course-graph, server
docs/           APOSTLES_REDESIGN.md, ARCHITECTURE.md*, LAKEHOUSE_MIGRATION.md, engineering/
```

\* `docs/ARCHITECTURE.md` predates the FalkorDB/Voyage migration — where it disagrees with the
code, the code wins. `CLAUDE.md` reflects the current stack.
