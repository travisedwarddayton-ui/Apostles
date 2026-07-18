"""Interaction-event capture — the structured half of the "learn student" loop.

Hermes's native memory handles conversational recall/personalization on the
channel side. THIS layer captures the structured signal those prose memories
can't provide: which concepts a student discusses, where confusion shows,
per surface — so the quizlet generator and the coach snapshot can steer.

One recorder for every chat surface (coach, concept chat, doc chat, paper
ask, channel brain). Fail-soft: capture must never break a chat.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

_CONFUSION_MARKERS = (
    "don't understand", "dont understand", "still confused", "confused",
    "makes no sense", "doesn't make sense", "doesnt make sense", "lost",
    "explain again", "explain differently", "what does that mean",
    "i don't get", "i dont get", "not clear", "unclear to me",
    "struggling with", "having trouble",
)


def _looks_confused(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _CONFUSION_MARKERS)


def _student_concepts(email: str) -> list[str]:
    """The student's known concept vocabulary (graph truth, not invented)."""
    try:
        from app.neo4j_driver import get_student_graph
        rows = get_student_graph(email).query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE|HAS_LESSON*0..1]->()-[:HAS_CHUNK*0..1]->()"
            "-[:MENTIONS*0..1]->(x) WITH DISTINCT x WHERE 'Concept' IN labels(x) "
            "RETURN x.name", {"e": email})
        names = [r[0] for r in rows.result_set if r and r[0]]
        if names:
            return names
    except Exception:
        pass
    try:  # simpler shape used by assignment_concepts / course concepts
        from app.neo4j_driver import get_student_graph
        rows = get_student_graph(email).query(
            "MATCH (s:Student {email:$e})-[*1..3]->(k:Concept) "
            "RETURN DISTINCT k.name LIMIT 400", {"e": email})
        return [r[0] for r in rows.result_set if r and r[0]]
    except Exception as e:
        logger.debug("[events] concept vocab unavailable: %s", e)
        return []


def _tag_concepts(text: str, vocab: list[str]) -> list[str]:
    """Deterministic lexical tagging against the student's own concept
    vocabulary — never invents a concept that isn't in their graph."""
    t = f" {(text or '').lower()} "
    hits = []
    for name in vocab:
        n = (name or "").strip()
        if len(n) < 4:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(n.lower())}(?![a-z0-9])", t):
            hits.append(n)
    # longest (most specific) first, cap the tail
    return sorted(set(hits), key=len, reverse=True)[:8]


async def record_interaction(email: str, surface: str, question: str,
                             answer: str = "", course_id: str | None = None) -> None:
    """Fire-and-forget capture of one chat exchange. Tenant-stamped."""
    try:
        vocab = _student_concepts(email)
        concepts = _tag_concepts(question, vocab) or _tag_concepts(answer, vocab)
        doc = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "surface": surface,
            "question": (question or "")[:1500],
            "concepts": concepts,
            "confusion": _looks_confused(question),
            "course_id": course_id,
        }
        from app.schema.tenant_keys import tenant_stamp
        doc.update(await tenant_stamp(email))
        from app.mongo_driver import get_db
        await get_db()["interaction_events"].insert_one(doc)
    except Exception as e:
        logger.warning("[events] capture failed (non-fatal): %s", e)


async def conversation_signals(email: str, days: int = 14) -> dict:
    """Aggregate recent chat signal: {discussed: [(concept, n)],
    confused: [concept], recent_questions: [str]}. Empty dict-shape when
    nothing captured — callers degrade gracefully."""
    out = {"discussed": [], "confused": [], "recent_questions": []}
    try:
        from app.mongo_driver import get_db
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        counts: dict[str, int] = {}
        confused: dict[str, int] = {}
        async for ev in get_db()["interaction_events"].find(
                {"student_email": email, "ts": {"$gte": since}},
                {"concepts": 1, "confusion": 1, "question": 1}
                ).sort("ts", -1).limit(200):
            for c in ev.get("concepts") or []:
                counts[c] = counts.get(c, 0) + 1
                if ev.get("confusion"):
                    confused[c] = confused.get(c, 0) + 1
            if len(out["recent_questions"]) < 5 and ev.get("question"):
                out["recent_questions"].append(ev["question"][:200])
        out["discussed"] = sorted(counts.items(), key=lambda kv: -kv[1])[:10]
        out["confused"] = sorted(confused, key=lambda c: -confused[c])[:5]
    except Exception as e:
        logger.warning("[events] signal read failed: %s", e)
    return out
