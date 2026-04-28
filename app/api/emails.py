"""Email API — embedding, search, stats, triage over Neo4j PortalEmail nodes."""

import logging

import numpy as np
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.neo4j_driver import get_neo4j
from app.graph.embedder import embed_text, embed_texts

logger = logging.getLogger(__name__)
router = APIRouter()


def _get_student_email(request: Request) -> str:
    header = request.headers.get("X-Student-Email")
    if header:
        return header
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


# ---------------------------------------------------------------------------
# Embedding endpoint (used by agent service)
# ---------------------------------------------------------------------------

class EmbedRequest(BaseModel):
    text: str | None = None
    texts: list[str] | None = None


@router.post("/embed")
async def embed(body: EmbedRequest):
    if body.texts:
        return {"embeddings": embed_texts(body.texts)}
    if body.text:
        return {"embedding": embed_text(body.text)}
    raise HTTPException(400, "Provide 'text' or 'texts'")


# ---------------------------------------------------------------------------
# Search (vector similarity over Neo4j PortalEmail nodes)
# ---------------------------------------------------------------------------

class SearchRequest(BaseModel):
    query: str
    limit: int = 10


@router.post("/emails/search")
async def search_emails(request: Request, body: SearchRequest):
    """Semantic search over PortalEmail nodes using in-memory cosine similarity."""
    email = _get_student_email(request)
    query_embedding = embed_text(body.query)
    query_vec = np.array(query_embedding, dtype=np.float32)

    driver = get_neo4j()
    with driver.session() as s:
        result = s.run(
            """
            MATCH (pe:PortalEmail {student_email: $email})
            WHERE pe.embedding IS NOT NULL
            RETURN pe.subject AS subject, pe.from_addr AS from_addr,
                   pe.from_name AS from_name, pe.snippet AS snippet,
                   pe.date AS date, pe.is_read AS is_read,
                   pe.embedding AS embedding
            """,
            email=email,
        )
        docs = list(result)

    scored = []
    for doc in docs:
        doc_vec = np.array(doc["embedding"], dtype=np.float32)
        score = float(np.dot(query_vec, doc_vec))
        scored.append({
            "subject": doc["subject"],
            "from_addr": doc["from_addr"],
            "from_name": doc.get("from_name") or "",
            "snippet": doc.get("snippet") or "",
            "date": doc.get("date"),
            "is_read": doc.get("is_read"),
            "score": round(score, 4),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:body.limit]


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

@router.get("/emails/stats")
async def email_stats(request: Request):
    email = _get_student_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (pe:PortalEmail {student_email: $email})
            RETURN count(pe) AS total,
                   sum(CASE WHEN pe.is_read = false THEN 1 ELSE 0 END) AS unread
            """,
            email=email,
        ).single()
        if not r or r["total"] == 0:
            return {"total": 0, "unread": 0, "categories": {}}

        cats = s.run(
            """
            MATCH (pe:PortalEmail {student_email: $email})
            WHERE pe.category IS NOT NULL
            RETURN pe.category AS category, count(pe) AS count
            ORDER BY count DESC LIMIT 20
            """,
            email=email,
        )
        return {
            "total": r["total"],
            "unread": r["unread"],
            "categories": {row["category"]: row["count"] for row in cats},
        }


# ---------------------------------------------------------------------------
# Recent + Triage
# ---------------------------------------------------------------------------

@router.get("/emails/recent")
async def recent_emails(request: Request, limit: int = 20, category: str | None = None):
    email = _get_student_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        where = "WHERE pe.student_email = $email"
        params: dict = {"email": email, "limit": limit}
        if category:
            where += " AND pe.category = $category"
            params["category"] = category
        result = s.run(
            f"""
            MATCH (pe:PortalEmail)
            {where}
            RETURN pe.message_id AS message_id, pe.subject AS subject,
                   pe.from_addr AS from_addr, pe.from_name AS from_name,
                   pe.date AS date, pe.snippet AS snippet,
                   pe.is_read AS is_read, pe.category AS category
            ORDER BY pe.date DESC LIMIT $limit
            """,
            **params,
        )
        return [dict(r) for r in result]


@router.get("/emails/triage")
async def triage_emails(request: Request):
    email = _get_student_email(request)
    priority_order = ["academic", "finance", "career", "transactional", "social", "marketing", "general"]
    driver = get_neo4j()
    with driver.session() as s:
        result = s.run(
            """
            MATCH (pe:PortalEmail {student_email: $email, is_read: false})
            RETURN pe.message_id AS message_id, pe.subject AS subject,
                   pe.from_addr AS from_addr, pe.from_name AS from_name,
                   pe.date AS date, pe.snippet AS snippet,
                   pe.category AS category
            ORDER BY pe.date DESC LIMIT 50
            """,
            email=email,
        )
        grouped: dict = {}
        for e in result:
            cat = e.get("category") or "general"
            grouped.setdefault(cat, []).append(dict(e))

    return [
        {"category": cat, "count": len(grouped[cat]), "emails": grouped[cat]}
        for cat in priority_order if cat in grouped
    ]
