# Dio Platform

AI-powered student life management. Students log in with university credentials (OAuth2), the app syncs their email + calendar, builds a Neo4j knowledge graph (DAG) of their academic life, and generates study recommendations via graph traversal.

## Architecture

- **Backend:** FastAPI (Python 3.12)
- **Database:** PostgreSQL (auth, sessions, tenant config) + Neo4j (student academic DAG)
- **Cache:** Redis (sessions, job queue)
- **Frontend:** Jinja2 templates + HTMX + vis.js (DAG visualization)
- **Background:** Worker process for continuous email/calendar sync

## How It Works

1. Student opens `dio.app`, enters university domain (e.g., `heritage.edu`)
2. App detects email provider via MX lookup (Microsoft 365 or Google Workspace)
3. Redirects to Microsoft/Google OAuth — student signs in with .edu credentials
4. App receives OAuth tokens, syncs email + calendar via Graph API / Gmail API
5. Parser extracts academic entities (courses, assignments, exams) from raw data
6. Graph builder creates Neo4j DAG with dependency edges
7. Nudge engine traverses DAG for critical path, conflicts, study recommendations
8. Dashboard renders the student's academic graph + actionable nudges

## Key Directories

```
app/
├── auth/       # OAuth2 flows (Microsoft + Google), MX detection
├── sync/       # Email + calendar sync (Graph API, Gmail API)
├── graph/      # Neo4j graph builder, Cypher queries, DAG traversal
├── nudges/     # Study recommendation engine
├── models/     # SQLAlchemy models (Student, University, SyncState)
├── templates/  # Jinja2 HTML templates (login, dashboard)
```

## Running Locally

```bash
docker compose up        # Starts: web, worker, postgres, neo4j, redis
open http://localhost:8000
```

## Multi-Tenant Model

Each university is a tenant. Isolation is via `student_id` on Neo4j nodes and `university_id` foreign key in Postgres. No per-university containers needed — shared infra, logical isolation.

## OAuth Requirements

- **Microsoft Entra:** Multi-tenant app registration (portal.azure.com)
- **Google Cloud Console:** OAuth2 credentials
- **Per-university:** IT admin must whitelist the app once (standard for all edu apps)

## Conventions

- Python 3.12, type hints, ruff for linting
- Conventional commits (`feat:`, `fix:`, `docs:`)
- No cross-module imports — routers call services, services call queries
- Neo4j for graph data, Postgres for relational data — never mix
