"""Email API — embedding, search, stats, triage over MongoDB emails.

Emails are scraped by the TypeScript email_agent (browser automation).
Python handles: embedding generation, vector search, NER categorization.
MongoDB is the email store. Neo4j is for course structure only.
"""

import logging

import numpy as np
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.mongo import get_mongo_db
from app.graph.embedder import embed_text, embed_texts

logger = logging.getLogger(__name__)
router = APIRouter()


def _get_student_email(request: Request) -> str:
    """Get email from X-Student-Email header (service-to-service) or session."""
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
    """Generate vector embeddings for text(s). Used by the agent service."""
    if body.texts:
        return {"embeddings": embed_texts(body.texts)}
    if body.text:
        return {"embedding": embed_text(body.text)}
    raise HTTPException(400, "Provide 'text' or 'texts'")


# ---------------------------------------------------------------------------
# Search (vector similarity over MongoDB emails)
# ---------------------------------------------------------------------------

class SearchRequest(BaseModel):
    query: str
    limit: int = 10


@router.post("/emails/search")
async def search_emails(request: Request, body: SearchRequest):
    """Semantic search over MongoDB emails using cosine similarity.

    For production: replace with MongoDB Atlas vector search index.
    """
    email = _get_student_email(request)
    query_embedding = embed_text(body.query)
    query_vec = np.array(query_embedding, dtype=np.float32)

    db = get_mongo_db()
    cursor = db.emails.find(
        {"student_email": email, "embedding": {"$exists": True}},
        {"embedding": 1, "subject": 1, "from_addr": 1, "from_name": 1,
         "snippet": 1, "date": 1, "is_read": 1},
    )

    scored = []
    async for doc in cursor:
        doc_vec = np.array(doc["embedding"], dtype=np.float32)
        score = float(np.dot(query_vec, doc_vec))
        scored.append({
            "subject": doc["subject"],
            "from_addr": doc["from_addr"],
            "from_name": doc.get("from_name", ""),
            "snippet": doc.get("snippet", ""),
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
    """Email collection stats for a student."""
    email = _get_student_email(request)
    db = get_mongo_db()

    pipeline = [
        {"$match": {"student_email": email}},
        {"$group": {
            "_id": None,
            "total": {"$sum": 1},
            "unread": {"$sum": {"$cond": [{"$eq": ["$is_read", False]}, 1, 0]}},
        }},
    ]
    result = await db.emails.aggregate(pipeline).to_list(1)
    if not result:
        return {"total": 0, "unread": 0, "categories": {}}

    cat_pipeline = [
        {"$match": {"student_email": email}},
        {"$group": {"_id": "$category", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    cats = await db.emails.aggregate(cat_pipeline).to_list(20)

    return {
        "total": result[0]["total"],
        "unread": result[0]["unread"],
        "categories": {c["_id"]: c["count"] for c in cats if c["_id"]},
    }


# ---------------------------------------------------------------------------
# Recent + Triage
# ---------------------------------------------------------------------------

@router.get("/emails/recent")
async def recent_emails(request: Request, limit: int = 20, category: str | None = None):
    """Get recent emails, optionally filtered by category."""
    email = _get_student_email(request)
    db = get_mongo_db()

    query: dict = {"student_email": email}
    if category:
        query["category"] = category

    cursor = db.emails.find(query, {"embedding": 0}).sort("date", -1).limit(limit)
    return [doc async for doc in cursor]


@router.get("/emails/triage")
async def triage_emails(request: Request):
    """Unread emails grouped by priority category."""
    email = _get_student_email(request)
    db = get_mongo_db()

    priority_order = [
        "academic", "finance", "career", "transactional",
        "social", "marketing", "general",
    ]

    cursor = db.emails.find(
        {"student_email": email, "is_read": False},
        {"embedding": 0},
    ).sort("date", -1).limit(50)

    grouped: dict = {}
    async for e in cursor:
        cat = e.get("category", "general")
        grouped.setdefault(cat, []).append(e)

    result = []
    for cat in priority_order:
        if cat in grouped:
            result.append({
                "category": cat,
                "count": len(grouped[cat]),
                "emails": grouped[cat],
            })
    return result
