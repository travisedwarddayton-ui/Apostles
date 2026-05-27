"""Brightspace LMS — serves course/module/assignment/resource data from Neo4j graph."""

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


class BrightspaceConnectRequest(BaseModel):
    portal_url: str   # e.g. https://brightspace.nyu.edu
    api_token: str


@router.post("/brightspace/connect")
async def brightspace_connect(request: Request, body: BrightspaceConnectRequest):
    """Save a Brightspace API token so the agent can crawl the student's LMS."""
    student_email = _require_student(request)
    portal_url = body.portal_url.rstrip("/")
    university_domain = portal_url.split("//")[-1].split("/")[0]  # brightspace.nyu.edu
    now = datetime.now(timezone.utc).isoformat()

    graph = get_student_graph(student_email)
    graph.query("""
        MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
        SET ps.token_type    = 'bearer',
            ps.access_token  = $token,
            ps.portal_url    = $portal_url,
            ps.status        = 'active',
            ps.connected_at  = $now
        """, {"email": student_email, "domain": university_domain, "token": body.api_token, "portal_url": portal_url, "now": now})
    return {"connected": True, "university_domain": university_domain}


@router.get("/brightspace/session-status")
async def brightspace_session_status(request: Request):
    """Check whether the student has a Brightspace session saved."""
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (ps:PortalSession {student_email: $email, status: 'active'})
        RETURN ps.portal_url AS portal_url, ps.university_domain AS domain
        LIMIT 1
        """, {"email": student_email})
    rec = first_dict(result)
    if rec:
        return {"connected": True, "portal_url": rec[0], "domain": rec[1]}
    return {"connected": False}


@router.post("/brightspace/crawl")
async def brightspace_crawl(request: Request):
    """Trigger a full crawl of the student's Brightspace courses."""
    student_email = _require_student(request)

    from app.config import settings
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        f"Crawl Brightspace for student {student_email}. "
                        "Strategy: (1) Use lms_detect to identify the LMS platform. "
                        "(2) Fetch all active courses via lms_api_fetch. "
                        "(3) For each course fetch modules, assignments, files, pages, and syllabus. "
                        "(4) Scan all content bodies for embedded resource links. "
                        "(5) Write everything to Neo4j via lms_graph_write incrementally. "
                        "Start immediately — do not wait for all courses before writing."
                    ),
                    "student_email": student_email,
                    "agent": "brightspace_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"Brightspace crawl trigger failed: {e}")

    return {"crawling": True}


def _require_student(request: Request) -> str:
    # Browser → session cookie. Tooling (worker, curl) → X-Student-Email header.
    email = request.session.get("student_email") or request.headers.get("X-Student-Email")
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


@router.get("/brightspace/courses")
async def get_courses(request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        WITH c,
             count(DISTINCT a) AS assignment_count,
             count(DISTINCT m) AS module_count,
             min(CASE WHEN a.due_date IS NOT NULL AND a.due_date > toString(date()) THEN a.due_date END) AS next_due
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
               c.term AS term, c.instructor AS instructor, c.color AS color,
               c.lms_url AS lms_url, c.credits AS credits,
               c.description AS description,
               c.last_crawled_at AS last_crawled_at, c.crawl_status AS crawl_status,
               assignment_count, module_count, next_due
        ORDER BY c.title ASC
        """, {"email": student_email})
    courses = []
    for row in result.result_set:
        last_crawled = row[8]  # last_crawled_at
        if hasattr(last_crawled, "iso_format"):
            last_crawled = last_crawled.iso_format()
        courses.append({
            "lms_id": row[0], "title": row[1], "code": row[2],
            "term": row[3], "instructor": row[4],
            "color": row[6] or "#4A90D9", "lms_url": row[7],
            "credits": row[8], "description": row[9],
            "last_crawled_at": last_crawled,
            "crawl_status": row[10],
            "assignment_count": row[11] or 0,
            "module_count": row[12] or 0,
            "next_due": row[13],
        })
    return {"courses": courses, "count": len(courses)}


def _letter_for_pct(pct: float | None) -> str | None:
    """Map a 0–100 percentage to a US letter grade. Returns None if pct is None."""
    if pct is None:
        return None
    if pct >= 93: return "A"
    if pct >= 90: return "A-"
    if pct >= 87: return "B+"
    if pct >= 83: return "B"
    if pct >= 80: return "B-"
    if pct >= 77: return "C+"
    if pct >= 73: return "C"
    if pct >= 70: return "C-"
    if pct >= 67: return "D+"
    if pct >= 63: return "D"
    if pct >= 60: return "D-"
    return "F"


@router.get("/courses/workbench")
async def workbench_courses(request: Request):
    """Course-portal data shaped for the Workbench course view.

    Returns each enrolled course with a current cumulative grade (sum
    earned / sum possible across LMSGrade items), a derived letter, the
    next upcoming assignment title + due date, and counts. Plus a flat
    recent-activity stream from grade postings and announcements.
    """
    student_email = _require_student(request)
    graph = get_student_graph(student_email)

    # ── courses + grade roll-up + next assignment ────────────────────────────
    res = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_GRADE]->(g:LMSGrade)
        WITH c,
             sum(coalesce(toFloat(g.points_earned), 0.0))   AS earned,
             sum(coalesce(toFloat(g.points_possible), 0.0)) AS possible,
             count(g)                                       AS grade_count
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date IS NOT NULL AND a.due_date >= toString(date())
        WITH c, earned, possible, grade_count, a
        ORDER BY a.due_date ASC
        WITH c, earned, possible, grade_count, collect(a)[0..1] AS next_list
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(allA:LMSAssignment)
        WITH c, earned, possible, grade_count, next_list, count(allA) AS asg_total
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        RETURN c.lms_id      AS lms_id,
               c.title       AS title,
               c.code        AS code,
               c.term        AS term,
               c.instructor  AS instructor,
               c.color       AS color,
               c.lms_url     AS lms_url,
               c.credits     AS credits,
               earned, possible, grade_count,
               next_list,
               asg_total,
               count(DISTINCT m) AS module_count
        ORDER BY c.title ASC
    """, {"email": student_email})

    courses = []
    for row in res.result_set:
        earned, possible, grade_count = float(row[8] or 0), float(row[9] or 0), int(row[10] or 0)
        pct = (100.0 * earned / possible) if possible > 0 else None
        # next_list is a Cypher list of node objects; FalkorDB returns them as
        # raw nested lists ([id, labels, properties, ...]). Use node_props.
        next_a = None
        nxt_raw = row[11] or []
        if nxt_raw:
            try:
                p = node_props(nxt_raw[0])
                next_a = {"title": p.get("title"), "due_date": p.get("due_date"), "lms_id": p.get("lms_id")}
            except Exception:
                next_a = None
        courses.append({
            "lms_id": row[0],
            "title": row[1],
            "code": row[2],
            "term": row[3],
            "instructor": row[4],
            "color": row[5] or "#57068C",
            "lms_url": row[6],
            "credits": row[7],
            "current_pct": round(pct, 1) if pct is not None else None,
            "current_letter": _letter_for_pct(pct),
            "grade_count": grade_count,
            "assignment_count": int(row[12] or 0),
            "module_count": int(row[13] or 0),
            "next_assignment": next_a,
        })

    # ── recent activity (grade postings + announcements) ─────────────────────
    activity: list[dict] = []
    try:
        grade_res = graph.query("""
            MATCH (c:LMSCourse)-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.last_crawled_at IS NOT NULL
            RETURN c.code, c.title, g.item_name, g.points_earned,
                   g.points_possible, g.letter_grade, g.last_crawled_at
            ORDER BY g.last_crawled_at DESC LIMIT 8
        """)
        for r in grade_res.result_set:
            code, title, item, pe, pp, letter, ts = r
            try:
                pct_one = (100.0 * float(pe) / float(pp)) if pp else None
            except Exception:
                pct_one = None
            activity.append({
                "kind": "grade",
                "course": code or title,
                "text": f"grade posted: {item or 'item'}" + (f" · {int(pe)}/{int(pp)}" if pp else ""),
                "letter": letter or _letter_for_pct(pct_one),
                "ts": str(ts) if ts else None,
            })
    except Exception as e:
        logger.debug("grade activity skipped: %s", e)

    try:
        ann_res = graph.query("""
            MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            WHERE an.posted_at IS NOT NULL
            RETURN c.code, c.title, an.title, an.posted_at
            ORDER BY an.posted_at DESC LIMIT 6
        """)
        for r in ann_res.result_set:
            code, title, atitle, ts = r
            activity.append({
                "kind": "announcement",
                "course": code or title,
                "text": atitle or "new announcement",
                "letter": None,
                "ts": str(ts) if ts else None,
            })
    except Exception as e:
        logger.debug("announcement activity skipped: %s", e)

    activity.sort(key=lambda a: a["ts"] or "", reverse=True)
    activity = activity[:14]

    return {
        "courses": courses,
        "activity": activity,
        "term": (courses[0]["term"] if courses else None),
        "total_courses": len(courses),
        "total_credits": sum(c.get("credits") or 0 for c in courses),
    }


@router.get("/brightspace/course/{lms_id}")
async def get_course_detail(lms_id: str, request: Request):
    """Return everything the LangGraph chain has captured for one course:
      - course meta (incl SyllabusDetector tag if any)
      - per-module item list (resources via the CORRECT HAS_ITEM rel)
      - standalone assignments
      - announcements / discussions / grades / calendar events
      - syllabus card (the LMSResource SyllabusDetector chose)
      - extraction state per resource (chunk_count, processed_at)
      - rollup counts so the UI can render header pills
    The dashboard's drill-down panel consumes this in one round-trip.
    """
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    r = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lms_id})
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
               c.term AS term, c.instructor AS instructor,
               c.color AS color, c.lms_url AS lms_url, c.credits AS credits
        """, {"email": student_email, "lms_id": lms_id}).result_set
    if not r:
        raise HTTPException(404, "Course not found")
    r0 = r[0]
    course = {"lms_id": r0[0], "title": r0[1], "code": r0[2],
              "term": r0[3], "instructor": r0[4],
              "color": r0[5] or "#4A90D9", "lms_url": r0[6],
              "credits": r0[7]}

    # Per-module roll-up. Writers (agents/src/course-graph/_persist.ts):
    #   (c:LMSCourse)-[:HAS_MODULE]->(m:LMSModule)-[:HAS_ITEM]->(:LMSResource)
    #   (c:LMSCourse)-[:HAS_MODULE]->(m:LMSModule)-[:HAS_ITEM]->(:LMSAssignment)
    # Resources count their chunks so the UI can show extraction progress.
    mod_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(a:LMSAssignment)
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH m, a, count(DISTINCT k) AS a_concept_count
        ORDER BY a.due_date ASC
        WITH m, collect(
            CASE WHEN a IS NOT NULL THEN {
                lms_id: a.lms_id, title: a.title, due_date: a.due_date,
                points: a.points, html_url: a.html_url, description: a.description,
                has_summary: (a.summary IS NOT NULL AND a.summary <> ''),
                synthesized: coalesce(a.synthesized, false),
                processed_at: a.processed_at,
                submission_score: a.submission_score,
                submission_workflow: a.submission_workflow,
                completed_at: a.completed_at,
                concept_count: a_concept_count
            } END
        ) AS assignments
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(res:LMSResource)
        OPTIONAL MATCH (res)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, assignments, res, count(DISTINCT ch) AS chunk_count
        ORDER BY res.title ASC
        WITH m, assignments, collect(
            CASE WHEN res IS NOT NULL THEN {
                resource_id: res.resource_id,
                title: res.title,
                resource_type: res.resource_type,
                url: res.url,
                material_kind: coalesce(res.material_kind, res.kind),
                detection_method: res.detection_method,
                detection_confidence: res.detection_confidence,
                processed_at: res.processed_at,
                process_error: res.process_error,
                chunk_count: chunk_count
            } END
        ) AS resources
        RETURN m.lms_id AS lms_id, m.title AS title, m.position AS position,
               m.state AS state, m.unlock_date AS unlock_date,
               [a IN assignments WHERE a IS NOT NULL] AS assignments,
               [r IN resources WHERE r IS NOT NULL] AS resources
        ORDER BY m.position ASC
        """, {"lms_id": lms_id})
    modules = []
    for row in mod_result.result_set:
        modules.append({
            "lms_id": row[0], "title": row[1], "position": row[2],
            "state": row[3], "unlock_date": row[4],
            "assignments": row[5],
            "resources": row[6],
        })

    # Standalone assignments — those hung directly off the course, not under
    # any module. (NYU D2L: nearly all assignments are standalone via
    # HAS_ASSIGNMENT; some Canvas/D2L courses nest them via HAS_ITEM.)
    standalone_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (m:LMSModule)-[:HAS_ITEM]->(a)
        WITH a, count(DISTINCT m) AS module_count
        WHERE module_count = 0
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH a, count(DISTINCT k) AS concept_count
        RETURN a.lms_id AS lms_id, a.title AS title,
               a.due_date AS due_date, a.points AS points,
               a.html_url AS html_url, a.description AS description,
               (a.summary IS NOT NULL AND a.summary <> '') AS has_summary,
               coalesce(a.synthesized, false) AS synthesized,
               a.processed_at AS processed_at,
               a.submission_score AS submission_score,
               a.submission_workflow AS submission_workflow,
               a.completed_at AS completed_at,
               concept_count
        ORDER BY a.due_date ASC
        """, {"lms_id": lms_id})
    standalone = []
    for row in standalone_result.result_set:
        standalone.append({
            "lms_id": row[0], "title": row[1],
            "due_date": row[2], "points": row[3], "html_url": row[4], "description": row[5],
            "has_summary": row[6],
            "synthesized": row[7],
            "processed_at": row[8],
            "submission_score": row[9],
            "submission_workflow": row[10],
            "completed_at": row[11],
            "concept_count": row[12],
        })

    ann_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ANNOUNCEMENT]->(a:LMSAnnouncement) "
        "RETURN a.lms_id AS lms_id, a.title AS title, a.body AS body, "
        "       a.posted_at AS posted_at, a.author AS author "
        "ORDER BY a.posted_at DESC",
        {"lms_id": lms_id},
    )
    announcements = [
        {"lms_id": r[0], "title": r[1], "body": r[2], "posted_at": r[3], "author": r[4]}
        for r in ann_r.result_set
    ]

    disc_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_DISCUSSION]->(d:LMSDiscussion) "
        "RETURN d.lms_id AS lms_id, d.title AS title, d.body AS body, "
        "       d.posted_at AS posted_at, d.reply_count AS reply_count "
        "ORDER BY d.posted_at DESC",
        {"lms_id": lms_id},
    )
    discussions = [
        {"lms_id": r[0], "title": r[1], "body": r[2], "posted_at": r[3], "reply_count": r[4]}
        for r in disc_r.result_set
    ]

    grade_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_GRADE]->(g:LMSGrade) "
        "RETURN g.lms_id AS lms_id, g.item_name AS item_name, "
        "       g.points_earned AS points_earned, g.points_possible AS points_possible, "
        "       g.letter_grade AS letter_grade, g.weighted_pct AS weighted_pct "
        "ORDER BY g.item_name ASC",
        {"lms_id": lms_id},
    )
    grades = [
        {"lms_id": r[0], "item_name": r[1], "points_earned": r[2],
         "points_possible": r[3], "letter_grade": r[4], "weighted_pct": r[5]}
        for r in grade_r.result_set
    ]

    cal_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_CALENDAR_EVENT]->(ev:LMSCalendarEvent) "
        "RETURN ev.lms_id AS lms_id, ev.title AS title, ev.start AS start, "
        "       ev.end AS end, ev.location AS location, ev.description AS description "
        "ORDER BY ev.start ASC",
        {"lms_id": lms_id},
    )
    calendar_events = [
        {"lms_id": r[0], "title": r[1], "start": r[2], "end": r[3],
         "location": r[4], "description": r[5]}
        for r in cal_r.result_set
    ]

    # Quizzes — modules sometimes carry LMSQuiz via HAS_ITEM; the
    # CourseAgent doesn't currently write any HAS_QUIZ edges. Look in
    # both places for forward-compat.
    quiz_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id}) "
        "OPTIONAL MATCH (c)-[:HAS_QUIZ]->(q1:LMSQuiz) "
        "OPTIONAL MATCH (c)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(q2:LMSQuiz) "
        "WITH collect(DISTINCT q1) + collect(DISTINCT q2) AS qs "
        "UNWIND qs AS q "
        "WITH DISTINCT q WHERE q IS NOT NULL "
        "RETURN q.lms_id AS lms_id, q.title AS title, q.due_date AS due_date, "
        "       q.start_date AS start_date, q.attempts_allowed AS attempts_allowed, "
        "       q.time_limit_min AS time_limit_min, q.points_possible AS points_possible "
        "ORDER BY q.due_date ASC",
        {"lms_id": lms_id},
    )
    quizzes = [
        {"lms_id": r[0], "title": r[1], "due_date": r[2], "start_date": r[3],
         "attempts_allowed": r[4], "time_limit_min": r[5], "points_possible": r[6]}
        for r in quiz_r.result_set
    ]

    # Syllabus card — first :LMSResource tagged kind='syllabus' (set by
    # SyllabusDetector). Includes its chunk count so the UI knows whether
    # /api/syllabus/{id}/text will return extracted text or fall back to
    # inline-PDF render.
    syl_r = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE*1..3]->(:LMSModule)
              -[:HAS_ITEM]->(res:LMSResource)
        WHERE toLower(coalesce(res.material_kind, res.kind, '')) = 'syllabus'
           OR toLower(coalesce(res.title, '')) CONTAINS 'syllabus'
        OPTIONAL MATCH (res)-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN coalesce(res.resource_id, res.id) AS resource_id,
               res.title AS title, res.url AS url,
               coalesce(res.resource_type, res.type) AS file_type,
               res.detection_method AS detection_method,
               res.detection_confidence AS detection_confidence,
               count(ch) AS chunk_count
        ORDER BY coalesce(res.detection_confidence, 0) DESC
        LIMIT 1
        """,
        {"lms_id": lms_id},
    )
    syllabus = None
    if syl_r.result_set:
        sr = syl_r.result_set[0]
        syllabus = {
            "resource_id": sr[0], "title": sr[1], "url": sr[2],
            "file_type": sr[3],
            "detection_method": sr[4], "detection_confidence": sr[5],
            "chunk_count": int(sr[6] or 0),
        }

    counts = {
        "modules": len(modules),
        "assignments": len(standalone) + sum(len(m.get("assignments", [])) for m in modules),
        "resources": sum(len(m.get("resources", [])) for m in modules),
        "announcements": len(announcements),
        "discussions": len(discussions),
        "grades": len(grades),
        "calendar_events": len(calendar_events),
        "quizzes": len(quizzes),
        "has_syllabus": syllabus is not None,
        "chunks": sum(r.get("chunk_count", 0) for m in modules for r in m.get("resources", [])),
    }

    return {
        "course": course,
        "modules": modules,
        "standalone_assignments": standalone,
        "announcements": announcements,
        "discussions": discussions,
        "grades": grades,
        "calendar_events": calendar_events,
        "quizzes": quizzes,
        "syllabus": syllabus,
        "counts": counts,
    }

@router.get("/brightspace/assignment/{lms_id}/resources")
async def get_assignment_resources(lms_id: str, request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    a = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id: $lms_id})
        RETURN a.title AS title, a.description AS description,
               a.due_date AS due_date, a.points AS points, a.html_url AS html_url
        LIMIT 1
        """, {"email": student_email, "lms_id": lms_id}).result_set[0]
    if not a:
        raise HTTPException(404, "Assignment not found")
    assignment = {"title": a[0], "description": a[1],
                  "due_date": a[2], "points": a[3], "html_url": a[4]}

    res_result = graph.query("""
        MATCH (a:LMSAssignment {lms_id: $lms_id})-[:HAS_RESOURCE]->(r:LMSResource)
        RETURN r.lms_id AS lms_id, r.title AS title, r.type AS type,
               r.url AS url, r.content AS content,
               r.file_size AS file_size, r.mime_type AS mime_type
        ORDER BY r.type ASC, r.title ASC
        """, {"lms_id": lms_id})
    resources = []
    for row in res_result.result_set:
        resources.append({
            "lms_id": row[0], "title": row[1], "type": row[2],
            "url": row[3], "content": row[4],
            "file_size": row[5], "mime_type": row[6],
        })

    return {"assignment": assignment, "resources": resources}


@router.get("/brightspace/crawl-status")
async def get_crawl_status(request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (s:Student {email: $email})
        OPTIONAL MATCH (s)-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (a)-[:HAS_RESOURCE]->(r:LMSResource)
        RETURN count(DISTINCT c) AS courses,
               count(DISTINCT a) AS assignments,
               count(DISTINCT r) AS resources
        """, {"email": student_email})
    rec = first_dict(result)
    counts = {
        "courses": rec[0] if rec else 0,
        "assignments": rec[1] if rec else 0,
        "resources": rec[2] if rec else 0,
    }
    return {"crawl_status": counts, "has_data": counts["courses"] > 0}
