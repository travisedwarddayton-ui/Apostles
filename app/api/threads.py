"""/api/threads — single endpoint that returns the dock data for v5.

The v5 "// threads" rail has four sections (orient, courses, concepts,
syllabi). The dashboard would otherwise fire three fetches on every
page load; this batches them so the rail renders synchronously.

Each section's per-item shape matches what the rail's renderer expects
verbatim — no client-side reshaping needed.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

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


def _current_term_prefixes() -> set[str]:
    """Same date → term-code mapping the courses-workbench endpoint uses
    so the dock shows the same courses the student saw in v4."""
    today = datetime.now(timezone.utc).date()
    yy = today.year % 100
    m = today.month
    if 1 <= m <= 5:
        return {f"SP{yy:02d}", f"J{yy:02d}"}
    if 6 <= m <= 7:
        return {f"SU{yy:02d}", f"SP{yy:02d}"}
    return {f"FA{yy:02d}"}


def _parse_code(raw: str | None) -> str | None:
    """FA25_MPATC-UE_1300_1_006  →  MPATC-UE 1300  (matches the dashboard
    JS heuristic so dock + main view show the same code)."""
    if not raw:
        return None
    import re as _re
    m = _re.search(r"([A-Z]{2,6}-[A-Z]{2})_(\d+)", raw)
    return f"{m.group(1)} {m.group(2)}" if m else raw


@router.get("/threads")
async def list_threads(request: Request):
    """Dock data in one round-trip."""
    email = _student_email(request)
    graph = get_student_graph(email)

    today = datetime.now(timezone.utc).date()
    # ── orient (always two static items) ─────────────────────────────────
    orient = [
        {"id": "today", "name": "today",
         "sub": today.strftime("%A %m.%d · brief ready").lower(),
         "icon": "●"},
        {"id": "week",  "name": "this week",
         "sub": _week_range_sub(today),
         "icon": "▦"},
    ]

    # ── courses (filtered to current term, same as workbench) ────────────
    prefixes = _current_term_prefixes()
    courses: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            OPTIONAL MATCH (c)-[:HAS_GRADE]->(g:LMSGrade)
            WITH c,
                 sum(coalesce(toFloat(g.points_earned), 0.0)) AS earned,
                 sum(coalesce(toFloat(g.points_possible), 0.0)) AS possible,
                 count(g) AS grade_count
            RETURN c.lms_id, c.title, c.code, c.instructor,
                   earned, possible, grade_count
            ORDER BY c.title
            """,
            {"email": email},
        )
        for r in rows.result_set:
            lms_id, title, code, instructor, earned, possible, gc = r
            up = (code or "").upper()
            if not any(up.startswith(p) for p in prefixes):
                continue
            pct = (100.0 * float(earned) / float(possible)) if possible else None
            human_code = _parse_code(code) or ""
            sub_parts = []
            if human_code:
                sub_parts.append(human_code.lower())
            if instructor:
                sub_parts.append(instructor.split()[-1].lower())
            if pct is not None:
                sub_parts.append(f"{pct:.0f}%")
            courses.append({
                "id": f"course-{lms_id}",
                "name": (title or human_code or "(untitled course)").lower(),
                "sub": " · ".join(sub_parts),
                "icon": "▣",
                "lms_id": lms_id,
                "code": human_code,
                "title": title,
                "grade_count": int(gc or 0),
                "grade_pct": round(pct, 1) if pct is not None else None,
            })
    except Exception as e:
        logger.debug("threads courses skipped: %s", e)

    # ── concepts (delegated to the canonical /concepts/list logic) ───────
    concepts: list[dict] = []
    try:
        # We inline a smaller scan instead of an HTTP self-call so this
        # single endpoint stays a single per-student round-trip.
        rows = graph.query(
            """
            MATCH (k:LMSConcept {student_email: $email})
            OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
            WITH k, count(DISTINCT r) AS breadth
            RETURN k.name, k.name_key, k.course_lms_id,
                   coalesce(k.mention_count, 0), breadth, k.last_seen_at
            ORDER BY (coalesce(k.mention_count, 0) + breadth) DESC,
                     k.last_seen_at DESC
            LIMIT 10
            """,
            {"email": email},
        )
        # Build a code-by-course map once
        course_codes: dict = {}
        try:
            cmap = graph.query("MATCH (c:LMSCourse) RETURN c.lms_id, c.code", {})
            for row in cmap.result_set:
                course_codes[row[0]] = _parse_code(row[1])
        except Exception:
            pass
        for r in rows.result_set:
            name, key, course_lms_id, mc, breadth, last_seen = r
            if not name or not key:
                continue
            human_code = course_codes.get(course_lms_id) or ""
            concepts.append({
                "id": f"concept-{key}",
                "key": key,
                "name": (name or "").strip(),
                "sub": (f"{human_code.lower()} · " if human_code else "") + _relative_when(last_seen),
                "icon": "○",
                "course_code": human_code,
                "mention_count": int(mc or 0),
                "resource_breadth": int(breadth or 0),
            })
    except Exception as e:
        logger.debug("threads concepts skipped: %s", e)

    # ── syllabi (lightweight — just the indexed ones, prefer current term) ─
    syllabi: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (c:LMSCourse {student_email: $email})
                  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            WHERE (toLower(coalesce(r.title, "")) CONTAINS "syllabus"
                   OR toLower(coalesce(r.material_kind, "")) = "syllabus")
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH c, r, count(ch) AS chunks
            RETURN coalesce(r.resource_id, r.id), r.title, c.code, chunks
            ORDER BY chunks DESC LIMIT 6
            """,
            {"email": email},
        )
        for r in rows.result_set:
            rid, title, code, chunks = r
            if not rid:
                continue
            human_code = _parse_code(code) or ""
            up = (code or "").upper()
            if not any(up.startswith(p) for p in _current_term_prefixes()):
                # Past-term syllabi go in if the student has no current
                # ones — handled by the "if syllabi is empty" caller.
                # Keep here but tag.
                pass
            syllabi.append({
                "id": f"syllabus-{rid}",
                "syllabus_id": rid,
                "name": (title or "syllabus").lower(),
                "sub": f"{human_code.lower()} · {chunks} chunks" if human_code else f"{chunks} chunks",
                "icon": "☰",
            })
    except Exception as e:
        logger.debug("threads syllabi skipped: %s", e)

    return {
        "student_email": email,
        "orient": orient,
        "courses": courses,
        "concepts": concepts,
        "syllabi": syllabi,
        "counts": {
            "courses": len(courses),
            "concepts": len(concepts),
            "syllabi": len(syllabi),
        },
    }


def _week_range_sub(today: date) -> str:
    """09.07 — 09.13 style range for the 'this week' thread sub-line."""
    start = today - timedelta(days=today.weekday())  # Monday
    end = start + timedelta(days=6)
    return f"{start.strftime('%m.%d')} — {end.strftime('%m.%d')}"


def _relative_when(ts) -> str:
    """'2:03 pm' / 'yesterday' / 'sunday' / '09.05' depending on
    recency. Matches the v5 mockup's concept-sub copy."""
    if not ts:
        return "indexed"
    try:
        s = str(ts).replace("Z", "+00:00")
        t = datetime.fromisoformat(s)
        now = datetime.now(timezone.utc)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        diff = now - t
        if diff.total_seconds() < 60 * 90:
            return t.strftime("%-I:%M %p").lower()
        if diff.days < 1:
            return t.strftime("%-I:%M %p").lower()
        if diff.days < 2:
            return "yesterday"
        if diff.days < 7:
            return t.strftime("%A").lower()
        return t.strftime("%m.%d")
    except Exception:
        return "indexed"


from datetime import timedelta  # noqa: E402  (used in _week_range_sub)
