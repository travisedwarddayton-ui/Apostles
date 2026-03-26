# Dio Platform

Semantic knowledge graph built from email + calendar. Students log in with OAuth, the app syncs their data, sentence-transformers creates vector embeddings, Neo4j stores the knowledge graph with vector indexes for semantic search.

## Architecture

- **Backend:** FastAPI (Python 3.12)
- **Database:** Neo4j only — nodes, edges, and vector embeddings
- **Embeddings:** sentence-transformers (all-MiniLM-L6-v2) — local, free, no API key
- **Frontend:** Jinja2 + HTMX + vis.js
- **Auth:** OAuth2 (Google + Microsoft)

## How It Works

1. Student logs in via Google/Microsoft OAuth
2. App syncs emails + calendar via API
3. Each email/event gets a vector embedding (384 dimensions)
4. Embeddings stored on Neo4j nodes with vector indexes
5. Semantic search: "find everything about finances" → vector similarity
6. Graph visualization shows connections between emails, contacts, events

## Stack

```
docker compose up → 3 containers:
  web    (FastAPI + sentence-transformers, port 8000)
  neo4j  (graph DB + vector indexes, ports 7474/7687)
  redis  (sessions, port 6379)
```

## Key Files

```
app/
├── auth/           # OAuth2 (Google + Microsoft), MX detection
├── sync/           # Email + calendar fetch
├── graph/
│   ├── builder.py  # Creates nodes with vector embeddings
│   ├── embedder.py # sentence-transformers embedding service
│   └── queries.py  # Semantic search + graph queries
├── nudges/         # Recommendations
├── store.py        # Neo4j-backed CRUD
└── templates/      # Login + dashboard
```

## No PostgreSQL. No Ollama. No external APIs for embeddings.

Neo4j is the single database. Embeddings are computed locally by sentence-transformers inside the web container.
