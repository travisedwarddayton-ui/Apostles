# Dio Platform — Student AI Assistant

## Core Principle: Agentic, Not Rules-Based

**Every intelligent decision in this app is made by an LLM agent, not by hardcoded rules or date math.**

This is non-negotiable. If you find yourself writing `if days_left <= 2: priority = CRITICAL` or any equivalent logic — stop. That decision belongs to the agent.

The agents have access to the full student context (emails, deadlines, action items, calendar, sender history) via Neo4j tools. They reason about importance, consequence, and urgency the same way a human advisor would.

## Architecture

- **Backend:** FastAPI (Python 3.12)
- **Agents:** Node.js/TypeScript service (`agents/`), `open-multi-agent` library, port 3100
- **Database:** Neo4j — knowledge graph (Student→EmailThread→Deadline→ActionItem etc.)
- **Email store:** MongoDB — raw email bodies, attachments, briefing cache
- **Cache:** Redis (sessions)
- **Auth:** OAuth2 (Google + Microsoft)
- **Embeddings:** sentence-transformers (all-MiniLM-L6-v2), local, no API key

## Stack

```
docker compose up:
  web     (FastAPI, port 8000)
  agents  (Node.js agent service, port 3100)
  worker  (background sync + mining)
  neo4j   (graph DB + vector indexes, ports 7474/7687)
  mongodb (email store, port 27017)
  redis   (sessions, port 6379)
```

## Agent Architecture

Agents are defined in `agents/src/agents/`. Each agent has:
- A `systemPrompt` describing its role and constraints
- A `tools[]` array filtering which tools it can see
- Access to `neo4j_query`, `neo4j_semantic_search`, `calendar_add`, `calendar_enrich`, `chart_create`, etc.

The orchestrator (`agents/src/orchestrator.ts`) registers all tools globally and routes invocations to the correct agent.

**No agent-to-agent direct calls.** Coordination happens through shared tools (e.g. email agent writes to calendar via `calendar_add`).

## Data Flow

1. Student logs in via OAuth
2. Worker syncs emails + calendar every 15 minutes
3. Email miner extracts entities (Deadline, ActionItem, FinancialEvent, etc.) into Neo4j
4. After mining, worker calls the **email agent** to generate a briefing — agent reasons over full context, caches result in MongoDB
5. Dashboard loads cached briefing instantly; falls back to live agent call if no cache

## Briefing — Agent-Generated

`app/mining/briefing.py` → `cache_agent_briefing()` calls the email agent with a prompt.
The agent uses `neo4j_query` and `neo4j_semantic_search` to decide what is actually urgent.
Result cached in `student_briefings` MongoDB collection.

**Never replace this with Cypher queries or date math. The agent decides priority.**

## Email Opening — Always In-App

Emails are NEVER opened in Gmail or any external tab. Every "Open" action calls `openEmail(gmail_id)` which uses the in-app modal reader (`/api/email/{gmail_id}`).

- No `gmail_url` fields anywhere — use `gmail_id` only
- No `https://mail.google.com` links in any API response
- The global click handler in `dashboard.html` intercepts any stray Gmail links as a safety net

Briefing items use `[[open:GMAIL_ID]]` markers which render as inline Open buttons.

## Calendar — Additive Only

The calendar agent NEVER removes or modifies existing items without explicit student approval.
- New items: `calendar_add` tool, title prefixed with 🤖
- Enrichment: `calendar_enrich` tool (writes only to `notes`/`enriched_at`)
- Removals: suggest only, wait for student to say yes

## Schema — Student as Root

All personal data is anchored to a `Student` node. Every query MUST filter by `student_email`. Nodes: `Student → EmailThread`, `Student → CalendarEvent`, `Student → Deadline`, etc. Schema isolation is enforced at query level — always pass `student_email` as a parameter.

## Key Files

```
app/
├── api/
│   ├── chat.py          # Chat endpoint → routes to agent service
│   ├── emails.py        # Email stats, search, triage
│   ├── gmail_actions.py # /email/{gmail_id} — in-app email reader
│   ├── calendar.py      # Calendar week/month/event endpoints
│   └── alerts.py        # Alerts + /briefing cache endpoint
├── auth/                # OAuth2 (Google + Microsoft)
├── mining/
│   ├── enrichment.py    # LLM entity extraction from emails
│   ├── alert_engine.py  # Fires alerts (source category gates priority)
│   └── briefing.py      # cache_agent_briefing() — agent-generated, never rules-based
├── sync/
│   ├── run.py           # Token refresh + sync orchestration
│   ├── worker.py        # Background loop: sync → mine → agent briefing
│   └── router.py        # /sync/mine endpoint
├── schema/
│   └── models.py        # Pydantic models — single source of truth for entity schema
└── store.py             # Neo4j student CRUD — always SET provider (not ON CREATE SET)

agents/src/
├── agents/
│   ├── email.ts         # Email agent — queries Neo4j, surfaces actions
│   ├── calendar.ts      # Calendar agent — add + enrich only, never delete
│   └── ...
├── tools/
│   ├── calendar-add.ts  # MERGE + ON CREATE SET — additive only
│   ├── calendar-enrich.ts # Writes only notes/enriched_at
│   └── ...
└── orchestrator.ts      # Tool registry + agent factory
```
