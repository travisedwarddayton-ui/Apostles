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


# ───────────────────────────────────────────────────────────────────────────
# cao-style triaged inbox — feeds the dashboard's email-agent briefing.
# Returns urgent/high/normal tiers + per-account counts.
# ───────────────────────────────────────────────────────────────────────────

# Sender-domain heuristics for the High tier. Order matters — first match wins.
_HIGH_SENDER_HINTS = (
    "canvas",            # Canvas LMS notifications
    "instructure",       # Canvas-as-Instructure
    "brightspace",       # Brightspace
    "blackboard",
    "registrar",
    "financial",
    "bursar",
    "advisor",
    "advising",
    "student.account",
    "ut.edu",            # university-internal mail (UT specifically)
    "spartans.ut.edu",
)

# Subject keywords that bump urgency one tier up.
_URGENT_SUBJECT_HINTS = (
    "urgent", "action required", "action needed",
    "response needed", "respond by", "respond today",
    "overdue", "past due", "missed",
    "final notice", "last chance", "expires today", "deadline today",
    "hold on your account",
)

# Subject keywords that mean "high" (still important but not panic-button).
_HIGH_SUBJECT_HINTS = (
    "due", "deadline", "exam", "midterm", "final exam",
    "assignment", "submission", "graded",
    "missing", "incomplete",
    "registration", "enrollment", "schedule change",
    "tuition", "payment", "scholarship",
)


def _classify_email(subject: str, from_addr: str) -> str:
    """Return 'urgent' | 'high' | 'normal' based on subject + sender heuristics."""
    s = (subject or "").lower()
    f = (from_addr or "").lower()

    if any(h in s for h in _URGENT_SUBJECT_HINTS):
        return "urgent"
    sender_is_high = any(h in f for h in _HIGH_SENDER_HINTS)
    subject_is_high = any(h in s for h in _HIGH_SUBJECT_HINTS)
    if sender_is_high and subject_is_high:
        return "urgent"
    if sender_is_high or subject_is_high:
        return "high"
    return "normal"


def _action_needed(subject: str, snippet: str) -> str | None:
    """Short label describing what the student should do, or None."""
    text = f"{subject or ''} {snippet or ''}".lower()
    if "respond" in text or "reply" in text:
        return "Reply needed"
    if "submit" in text or "submission" in text:
        return "Submission required"
    if "register" in text or "registration" in text:
        return "Register / enroll"
    if "pay" in text or "tuition" in text or "balance" in text:
        return "Payment action"
    if "graded" in text:
        return "Grade posted"
    if "deadline" in text or "due" in text:
        return "Deadline approaching"
    return None


def _row(rec: dict) -> dict:
    """Shape a Neo4j :PortalEmail record into the inbox-row format the UI expects."""
    subject = rec.get("subject") or ""
    from_addr = rec.get("from_addr") or ""
    snippet = rec.get("snippet") or rec.get("body", "")[:200]
    return {
        "uid": rec.get("message_id") or rec.get("id"),
        "accountId": rec.get("portal_domain") or "outlook.office.com",
        "subject": subject,
        "from": from_addr,
        "fromName": rec.get("from_name") or from_addr,
        "summary": snippet[:200],
        "snippet": snippet,
        "receivedAt": rec.get("date"),
        "actionNeeded": _action_needed(subject, snippet),
        "urgency": _classify_email(subject, from_addr),
        "isRead": bool(rec.get("is_read")),
        "provider": "outlook" if "outlook" in (rec.get("portal_domain") or "") else "google" if "google" in (rec.get("portal_domain") or "") or "gmail" in (rec.get("portal_domain") or "") else "outlook",
    }


@router.get("/email/inbox")
async def email_inbox(request: Request, refresh: bool = False, limit: int = 100):
    """
    Triaged inbox for the dashboard's email-agent briefing.
    Reads :PortalEmail nodes for the current student, classifies each by
    urgency heuristics, and returns urgent/high/normal tiers plus counts.

    Response:
        {
          fetchedAt, totalUnread, urgentCount, highCount, normalCount,
          urgent: [...], high: [...], normal: [...],
          byAccount: { "<portal_domain>": <count>, ... },
          reauthRequired: []   # Phase 5 will populate this
        }
    """
    email = _get_student_email(request)
    driver = get_neo4j()
    rows: list[dict] = []
    by_account: dict[str, int] = {}

    with driver.session() as s:
        result = s.run(
            """
            MATCH (e:PortalEmail {student_email: $email})
            WHERE e.is_dismissed IS NULL OR e.is_dismissed = false
            RETURN e.id AS id,
                   e.message_id AS message_id,
                   e.subject AS subject,
                   e.from_addr AS from_addr,
                   e.from_name AS from_name,
                   e.snippet AS snippet,
                   e.body AS body,
                   e.date AS date,
                   e.is_read AS is_read,
                   e.portal_domain AS portal_domain
            ORDER BY e.date DESC
            LIMIT $limit
            """,
            email=email,
            limit=limit,
        )
        for r in result:
            row = _row(dict(r))
            rows.append(row)
            by_account[row["accountId"]] = by_account.get(row["accountId"], 0) + 1

    urgent = [r for r in rows if r["urgency"] == "urgent"]
    high = [r for r in rows if r["urgency"] == "high"]
    normal = [r for r in rows if r["urgency"] == "normal"]
    total_unread = sum(1 for r in rows if not r["isRead"])

    from datetime import datetime, timezone
    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "totalUnread": total_unread,
        "urgentCount": len(urgent),
        "highCount": len(high),
        "normalCount": len(normal),
        "urgent": urgent,
        "high": high,
        "normal": normal,
        "byAccount": by_account,
        "reauthRequired": [],   # Phase 5 will populate
    }


@router.get("/email/inbox/stream")
async def email_inbox_stream(request: Request, refresh: bool = False):
    """
    SSE stream of inbox-load progress.  cao streams across multi-account fetches;
    pac currently has the data already in Neo4j, so we emit the canonical
    progress stages quickly and end with the same payload as /email/inbox.
    """
    from fastapi.responses import StreamingResponse
    import json as _json
    import asyncio

    email = _get_student_email(request)

    async def event_stream():
        def evt(name: str, data: dict) -> str:
            return f"event: {name}\ndata: {_json.dumps(data)}\n\n"

        yield evt("progress", {"stage": "loading",   "label": "Loading your inbox…", "pct": 5})
        await asyncio.sleep(0.2)
        yield evt("progress", {"stage": "fetching",  "label": "Fetching latest messages…", "pct": 35})
        await asyncio.sleep(0.2)
        yield evt("progress", {"stage": "analyzing", "label": "Triaging by urgency…", "pct": 70})

        # Re-use the same logic as /email/inbox (slight code dup beats coupling
        # the two routes — keeps the SSE handler self-contained).
        driver = get_neo4j()
        rows: list[dict] = []
        by_account: dict[str, int] = {}
        with driver.session() as s:
            result = s.run(
                """
                MATCH (e:PortalEmail {student_email: $email})
                WHERE e.is_dismissed IS NULL OR e.is_dismissed = false
                RETURN e.id AS id, e.message_id AS message_id,
                       e.subject AS subject, e.from_addr AS from_addr,
                       e.from_name AS from_name, e.snippet AS snippet,
                       e.body AS body, e.date AS date,
                       e.is_read AS is_read, e.portal_domain AS portal_domain
                ORDER BY e.date DESC LIMIT 100
                """,
                email=email,
            )
            for r in result:
                row = _row(dict(r))
                rows.append(row)
                by_account[row["accountId"]] = by_account.get(row["accountId"], 0) + 1

        urgent = [r for r in rows if r["urgency"] == "urgent"]
        high = [r for r in rows if r["urgency"] == "high"]
        normal = [r for r in rows if r["urgency"] == "normal"]

        yield evt("progress", {"stage": "indexing", "label": "Almost ready…", "pct": 95})
        await asyncio.sleep(0.1)

        from datetime import datetime, timezone
        yield evt("complete", {
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
            "totalUnread": sum(1 for r in rows if not r["isRead"]),
            "urgentCount": len(urgent),
            "highCount": len(high),
            "normalCount": len(normal),
            "urgent": urgent, "high": high, "normal": normal,
            "byAccount": by_account,
            "reauthRequired": [],
        })

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/email/message/{message_id:path}")
async def email_message(request: Request, message_id: str):
    """Return a single :PortalEmail node — used by the dashboard's email modal
    to render the full body (HTML when available, plaintext otherwise) inside
    a sandboxed iframe.

    Keyed by (student_email, message_id) since :PortalEmail is unique on that
    pair.  message_id is URL-decoded automatically by FastAPI's path converter.
    """
    email = _get_student_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        rec = s.run(
            """
            MATCH (e:PortalEmail {student_email: $email, message_id: $mid})
            RETURN e.id AS id, e.message_id AS message_id,
                   e.subject AS subject, e.from_addr AS from_addr,
                   e.from_name AS from_name, e.date AS date,
                   e.body AS body, e.body_html AS body_html,
                   e.snippet AS snippet, e.is_read AS is_read,
                   e.portal_domain AS portal_domain
            """,
            email=email, mid=message_id,
        ).single()
    if not rec:
        raise HTTPException(404, f"Email not found: {message_id}")
    body_text = rec["body"] or rec["snippet"] or ""
    return {
        "uid": rec["message_id"],
        "messageId": rec["message_id"],
        "id": rec["id"],
        "subject": rec["subject"],
        "from": rec["from_addr"],
        "fromName": rec["from_name"],
        "receivedAt": rec["date"],
        "snippet": rec["snippet"],
        "bodyText": body_text,
        "bodyHtml": rec["body_html"],
        "accountId": rec["portal_domain"],
        "isRead": bool(rec["is_read"]),
        "hasFullBody": bool(rec["body_html"]) or len(body_text) > 400,
    }


@router.post("/email/{message_id:path}/dismiss")
async def email_dismiss(request: Request, message_id: str):
    """Mark an email as dismissed so it drops out of the inbox briefing.
    Idempotent.  cao-platform parity — open an email = it's handled."""
    from datetime import datetime, timezone
    email = _get_student_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        result = s.run(
            """
            MATCH (e:PortalEmail {student_email: $email, message_id: $mid})
            SET e.is_dismissed = true,
                e.dismissed_at = $now,
                e.is_read = true
            RETURN e.message_id AS mid
            """,
            email=email, mid=message_id, now=datetime.now(timezone.utc).isoformat(),
        ).single()
    if not result:
        raise HTTPException(404, f"Email not found: {message_id}")
    return {"ok": True, "messageId": result["mid"]}


@router.post("/email/dismiss-all")
async def email_dismiss_all(request: Request, urgency: str | None = None):
    """Dismiss every email currently surfaced in the inbox briefing — useful
    for a "clear inbox" action.  Optional `urgency=urgent|high|normal` limits
    the wipe to one tier."""
    from datetime import datetime, timezone
    email = _get_student_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (e:PortalEmail {student_email: $email})
            WHERE e.is_dismissed IS NULL OR e.is_dismissed = false
            RETURN e.message_id AS mid, e.subject AS subject, e.from_addr AS from_addr
            """,
            email=email,
        )
        targets: list[str] = []
        for r in rows:
            if not urgency or _classify_email(r["subject"] or "", r["from_addr"] or "") == urgency:
                targets.append(r["mid"])
        if targets:
            s.run(
                """
                MATCH (e:PortalEmail {student_email: $email})
                WHERE e.message_id IN $mids
                SET e.is_dismissed = true, e.dismissed_at = $now, e.is_read = true
                """,
                email=email, mids=targets, now=datetime.now(timezone.utc).isoformat(),
            )
    return {"ok": True, "dismissed": len(targets)}


@router.post("/email/refresh")
async def email_refresh(request: Request):
    """Invalidate the inbox cache.  pac doesn't have a cache yet — this is a no-op
    that returns ok so the cao-ported frontend's refresh button works."""
    _get_student_email(request)
    return {"ok": True}


# ── Draft reply (Phase 4) ───────────────────────────────────────────────────
class DraftReplyRequest(BaseModel):
    student_email: str | None = None
    subject: str | None = None
    from_: str | None = None
    body: str | None = None

    class Config:
        # Accept "from" from the frontend; Pydantic forbids the reserved word as a
        # field name, so we expose it via alias.
        fields = {"from_": "from"}
        populate_by_name = True


@router.post("/email/draft-reply")
async def draft_reply(request: Request, body: DraftReplyRequest):
    """Generate an AI draft reply for the open email.

    Routes the prompt through the agent service's email_agent so the reply
    benefits from the same context window the chat already has.  Returns
    `{draft: "..."}` for the modal to drop into the textarea.
    """
    import httpx
    from app.config import settings
    from app.auth_utils import get_session_email

    email = body.student_email or get_session_email(request)
    subject = body.subject or "(no subject)"
    sender = body.from_ or "(unknown sender)"
    snippet = (body.body or "")[:1500]

    prompt = (
        "Draft a professional, concise reply to this email. "
        "Output ONLY the reply body — no preamble, no \"Here's a draft\", "
        "no signature unless natural. Match the formality of the sender.\n\n"
        f"Subject: \"{subject}\"\n"
        f"From: {sender}\n\n"
        f"Original email:\n{snippet}"
    )

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": prompt,
                    "student_email": email,
                    "agent": "email_agent",
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.ConnectError:
        raise HTTPException(503, "Agent service unavailable.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Drafting took too long.")
    except httpx.HTTPStatusError as e:
        raise HTTPException(502, f"Agent error: {e.response.text}")

    raw = (data.get("response") or "").strip()
    # Trim common preambles agents like to add despite the instruction.
    import re
    cleaned = re.sub(
        r"^(Sure|Here'?s? (a |the )?draft|Draft:?|I'?d be happy to help)[:\s\-—,.]*",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip().strip('"\'')

    return {"draft": cleaned or raw or "Could not generate a draft."}
