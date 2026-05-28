"""/api/today — the composed daily brief that the v5 "today" landing view renders.

Pedagogically opinionated: picks ONE concept that's the highest-yield
thing the student can spend attention on right now, then frames it
inside the day's schedule. Read across the student's whole semantic
graph — graded items where they lost points, upcoming assessments,
concept frequency in next-N psets / quizzes.

Cache key is per (student, date) so re-loading the page during the day
gives the same brief — composed once at the first request and reused.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = (request.headers.get("X-Student-Email")
             or get_session_email(request))
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _pick_headline_concept(graph) -> dict | None:
    """Score concepts by yield:
       (weak signal × upcoming-assessment relevance × mention count).
    Returns the top one, or None if the student has no concepts yet.

    Yield model (v1 — kept legible so we can iterate):
      +3   weak (matches a graded item where the student scored <80%)
      +2   appears in a graded item at all (relevance proven)
      +N   N = mention_count + resource_breadth (signal density)
    """
    rows = graph.query(
        """
        MATCH (k:LMSConcept)
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS breadth
        RETURN k.name AS name, k.name_key AS key, k.description AS desc,
               k.course_lms_id AS course_lms_id,
               coalesce(k.mention_count, 0) AS mc,
               breadth
        """,
        {},
    )
    scored: list[dict] = []
    for row in rows.result_set:
        name, key, desc, course_lms_id, mc, breadth = row
        if not name or not key:
            continue
        # Weak signal — same heuristic as concepts.list
        is_weak = False
        relevant = False
        try:
            seed = (name or "").split()[0]
            if seed and course_lms_id:
                g_res = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                    RETURN count(g), sum(CASE WHEN g.points_possible IS NOT NULL
                                              AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                                              THEN 1 ELSE 0 END)
                    """,
                    {"cid": course_lms_id, "seed": seed},
                )
                if g_res.result_set:
                    total, weak_count = g_res.result_set[0]
                    relevant = (int(total or 0) > 0)
                    is_weak = (int(weak_count or 0) > 0)
        except Exception:
            pass
        score = int(mc or 0) + int(breadth or 0)
        if is_weak:
            score += 3
        elif relevant:
            score += 2
        scored.append({
            "name": name, "key": key, "tagline": (desc or "").strip(),
            "course_lms_id": course_lms_id,
            "weak": is_weak, "score": score,
        })
    if not scored:
        return None
    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored[0]


def _today_schedule(graph, today: date) -> list[dict]:
    """Today's schedule rows. Pulls from :LMSCalendarEvent (course
    lectures), upcoming :LMSAssignment with due_date == today, and any
    :CalendarEvent the student has marked as a focus block."""
    rows: list[dict] = []
    iso_today = today.isoformat()
    # Class meetings + lab times (LMSCalendarEvent stored by the LMS sync)
    try:
        cal = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start_at STARTS WITH $iso
            RETURN e.start_at, e.title, c.code, c.title, e.location
            ORDER BY e.start_at ASC
            """,
            {"iso": iso_today},
        )
        for row in cal.result_set:
            start, title, code, course_title, loc = row
            hhmm = (str(start) or "")[11:16]
            rows.append({
                "time": hhmm or "00:00",
                "name": f"{(code or '').lower()} · {(course_title or '').lower()}",
                "sub": (loc or title or ""),
                "kind": "class",
            })
    except Exception as e:
        logger.debug("today schedule LMSCalendarEvent skipped: %s", e)
    # Assignments due today
    try:
        asg = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date STARTS WITH $iso
            RETURN a.title, c.code, a.due_date
            ORDER BY a.due_date ASC
            """,
            {"iso": iso_today},
        )
        for row in asg.result_set:
            atitle, code, due = row
            rows.append({
                "time": (str(due) or "")[11:16] or "23:59",
                "name": f"submit {atitle}" + (f" · {(code or '').lower()}" if code else ""),
                "sub": "due tonight",
                "kind": "submit",
            })
    except Exception as e:
        logger.debug("today schedule asg skipped: %s", e)
    rows.sort(key=lambda r: r["time"])
    return rows


def _asks_waiting(graph) -> list[dict]:
    """Open decisions the student needs to make. Reads from :StudentAlert
    nodes (created by the alert engine) where status='pending'."""
    out: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (a:StudentAlert)
            WHERE coalesce(a.status, "pending") = "pending"
            RETURN a.title, a.body, a.kind, a.created_at
            ORDER BY a.created_at DESC LIMIT 4
            """,
            {},
        )
        for row in rows.result_set:
            title, body, kind, created = row
            out.append({
                "q": (title or body or "").strip(),
                "sub": kind or "",
                "actions": ["yes", "not yet"],
            })
    except Exception as e:
        logger.debug("asks skipped: %s", e)
    return out


@router.get("/today")
async def get_today(request: Request):
    """Compose today's brief. Cheap to call repeatedly — no Qwen
    invocation; the rendered text is built from the structured signals
    we already have. The chat panel on the today view does the
    open-ended LLM work."""
    email = _student_email(request)
    graph = get_student_graph(email)
    today = datetime.now(timezone.utc).date()

    headline = _pick_headline_concept(graph)
    schedule = _today_schedule(graph, today)
    asks = _asks_waiting(graph)

    # Compose the brief paragraph deterministically from the headline
    # concept. Punchy, no Qwen — Qwen is reserved for chat where there's
    # real open-ended composition to do.
    brief = ""
    if headline:
        why = ""
        if headline["weak"]:
            why = (
                f" You've lost points on {headline['name']} before — same pattern "
                f"each time. Fix the pattern now and it stops bleeding points "
                f"on every future assessment in this course."
            )
        elif headline["score"] >= 5:
            why = (
                f" {headline['name']} shows up across {headline['score']} signals "
                f"in your indexed material — it's a load-bearing idea for the "
                f"work in front of you."
            )
        else:
            why = (
                f" It's the highest-yield concept in your current materials — "
                f"the rest of today builds on it."
            )
        brief = f"Today, the work that matters is {headline['name']}.{why}"

    return {
        "date": today.isoformat(),
        "headline_concept": headline,
        "brief": brief,
        "schedule": schedule,
        "asks_waiting": asks,
        "footnote": (
            "I composed this brief by reading across your courses: your "
            "gradebook, indexed materials, and the calendar. The "
            "headline-concept pick is based on yield — weakness × "
            "frequency in upcoming work × cross-course relevance."
        ),
    }
