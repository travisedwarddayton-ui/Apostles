"""Quizlets API — grounded flip-tile study decks per course.

  GET  /api/quizlets/decks               → current courses as decks + attempt stats
  GET  /api/quizlets/deck/{offering_id}  → deal the deck (no answer key in payload)
  POST /api/quizlets/attempt             → grade server-side + record the attempt

Attempts are the feature's data trail: append-only records in Mongo
(``quizlet_attempts``), graded against the server-cached deck so a client can
never mark itself correct.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.mongo_driver import get_db
from app.quizlets import deck as deckmod

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/quizlets")

_indexed = False


async def _attempts():
    global _indexed
    coll = get_db()["quizlet_attempts"]
    if not _indexed:
        await coll.create_index([("student_email", 1), ("offering_id", 1), ("ts", -1)])
        _indexed = True
    return coll


@router.get("/decks")
async def list_decks(request: Request):
    email = get_session_email(request)
    from app.populi.ingest import read_current_courses
    courses = read_current_courses(email)
    coll = await _attempts()
    stats: dict[str, dict] = {}
    async for row in coll.aggregate([
        {"$match": {"student_email": email}},
        {"$group": {"_id": "$offering_id",
                    "attempts": {"$sum": 1},
                    "correct": {"$sum": {"$cond": ["$correct", 1, 0]}},
                    "last": {"$max": "$ts"}}},
    ]):
        stats[str(row["_id"])] = {"attempts": row["attempts"], "correct": row["correct"],
                                  "last": row["last"].isoformat() if row.get("last") else None}
    decks = []
    for c in courses:
        off = str(c.get("lms_id"))
        cached = deckmod.read_cached_deck(email, off)
        decks.append({
            "offering_id": off, "code": c.get("code"), "title": c.get("title"),
            "cards": len(cached["cards"]) if cached else None,
            "stats": stats.get(off, {"attempts": 0, "correct": 0, "last": None}),
        })
    return {"decks": decks}


@router.get("/deck/{offering_id}")
async def open_deck(offering_id: str, request: Request, refresh: bool = False):
    email = get_session_email(request)
    from app.qwen import QwenError
    try:
        deck = await deckmod.get_deck(email, offering_id, refresh=refresh)
    except QwenError as e:
        logger.warning("[quizlets] generation model unavailable: %s", e)
        return {"cards": [], "error": "generation_model_down"}
    if not deck.get("cards"):
        return {"cards": [], "reason": deck.get("reason", "no_material")}
    return {"cards": deckmod.deal(deck), "total": len(deck["cards"])}


class Attempt(BaseModel):
    offering_id: str
    qid: str
    choice: int


@router.post("/attempt")
async def record_attempt(body: Attempt, request: Request):
    email = get_session_email(request)
    graded = deckmod.grade(email, body.offering_id, body.qid, body.choice)
    if graded is None:
        raise HTTPException(status_code=404, detail="Unknown card — the deck may have been refreshed; reload it.")
    coll = await _attempts()
    await coll.insert_one({
        "student_email": email, "offering_id": body.offering_id,
        "qid": body.qid, "question": graded["question"],
        "choice": body.choice, "chosen_text": graded["chosen_text"],
        "correct": graded["correct"], "ts": datetime.now(timezone.utc),
    })
    return {"correct": graded["correct"], "answer": graded["answer"],
            "why": graded["why"], "source": graded["source"]}
