# Dio Platform — AI Student Life Management

## What This Is
Dio is an AI-powered personal assistant that consolidates a student's entire academic and campus life into a single interface. It bridges Learning Management Systems (Canvas, Schoology) with daily campus living (dining, events, building hours) and adds an AI layer for study recommendations.

## Architecture

```
┌─────────────┐     ┌──────────────┐     ┌─────────────────┐
│   Frontend   │────▶│  API Gateway  │────▶│  Module Services │
│ React Native │     │   FastAPI     │     │                 │
└─────────────┘     └──────────────┘     │  canvas-sync    │
                                          │  student-profile│
                                          │  study-engine   │
                                          │  campus-life    │
                                          │  notifications  │
                                          └────────┬────────┘
                                                   │
                                          ┌────────▼────────┐
                                          │   PostgreSQL     │
                                          │   + Redis cache  │
                                          └─────────────────┘
```

## Modular Structure
Each module under `modules/` is an independent, context-window-sized unit:

| Module | Purpose | Owner |
|--------|---------|-------|
| `api-gateway` | FastAPI router, auth, rate limiting | Travis |
| `canvas-sync` | Canvas LMS API integration, data sync | Travis + Brooke |
| `student-profile` | Student data CRUD, SIS integration | Travis |
| `study-engine` | AI study recommendations, workload scoring, nudges | Travis |
| `campus-life` | Dining, events, building hours aggregation | Travis |
| `notifications` | Push/email notification delivery | Travis |
| `frontend` | React Native mobile + web UI | Travis |

## Contracts
`contracts/` holds OpenAPI specs and shared types. Modules communicate through these contracts — never by importing each other's source code directly.

- When modifying a module's API, update the contract FIRST
- Other modules depend on contracts, not implementations
- Run `scripts/validate-contracts.sh` to check compatibility

## Tech Stack
- **Language:** Python 3.12 (backend), TypeScript (frontend)
- **Backend Framework:** FastAPI
- **Database:** Cloud SQL (PostgreSQL 16) + Memorystore (Redis 7)
- **Frontend:** React Native (Expo)
- **AI/ML:** scikit-learn (study recommendations), Claude API (conversational features, future)
- **Infra:** GCP (Cloud Run + Docker), Terraform
- **CI/CD:** Cloud Build + GitHub Actions
- **Container:** Docker (all modules containerized)
- **Registry:** GCP Artifact Registry

## Development Conventions
- **Python:** Use `ruff` for linting, `pytest` for tests, type hints everywhere
- **TypeScript:** Use `eslint` + `prettier`, strict mode
- **Git:** One branch per issue (`auto/{issue-number}` for automated, `feat/{name}` for manual)
- **Commits:** Conventional commits (`feat:`, `fix:`, `docs:`, `test:`)
- **Tests:** Every module must have tests. No PR merges without green CI.
- **Docstrings:** Only where logic is non-obvious. Don't over-document.

## Data Domains (4 tiers)
1. **Core Student Profile** (SIS) — ID, name, email, year, major [Critical, MVP]
2. **Academic Schedule & Coursework** (LMS/SIS) — courses, schedules, assignments, exams, grades [Critical, MVP]
3. **Campus Life & Services** — dining, events, building hours, maps [High, Phase 2]
4. **Behavioral & Engagement** (platform-generated) — usage, study habits, preferences [Phase 3, Monetization]

## Key Decisions
- Canvas API is the primary LMS integration path (OAuth2)
- SIS integration requires institutional partnership agreements — design for pluggable SIS adapters
- MVP = domains 1+2 only (student profile + academic schedule)
- AI study nudges are rule-based + lightweight ML, NOT LLM-powered
- Data monetization is Phase 3 — don't build for it in MVP

## Project Management
- **GitHub Issues** = task queue (label `ready` for automated pickup)
- **Trello Board** = client-facing kanban (Gio observes progress)
- **GitHub Project** = dev-facing board
- When closing an issue, update the corresponding Trello card

## Team
- **Gio (Founder/CEO):** Student perspective, sample data, Heritage University contact, observes via Trello
- **Brooke (Business & Strategy):** Canvas API access, LMS strategy, pitch deck, partnerships
- **Travis (Data Architect):** Technical execution — this is your domain

## How to Work in This Repo
1. Read THIS file for global context
2. `cd` into the module you're working on
3. Read that module's `CLAUDE.md` for specific context
4. Read the relevant contract in `contracts/` for interfaces
5. Implement, test, commit
6. Never import across module boundaries — use contracts
