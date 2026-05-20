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


@router.get("/brightspace/course/{lms_id}")
async def get_course_detail(lms_id: str, request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    r = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lms_id})
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
               c.term AS term, c.instructor AS instructor,
               c.color AS color, c.lms_url AS lms_url, c.credits AS credits
        """, {"email": student_email, "lms_id": lms_id}).result_set[0]
    if not r:
        raise HTTPException(404, "Course not found")
    course = {"lms_id": r[0], "title": r[1], "code": r[2],
              "term": r[3], "instructor": r[4],
              "color": r[6] or "#4A90D9", "lms_url": r[7],
              "credits": r[8]}

    # Pre-compute concept count per assignment via a sub-query so we can
    # render a "RAG-ready" indicator without a per-row round-trip.
    # Canvas crawler wires modules to assignments via HAS_ITEM (matches
    # the module_items API surface).  Older crawls may also have
    # HAS_ASSIGNMENT — accept both.
    mod_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM|HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH m, a, count(DISTINCT k) AS concept_count ORDER BY a.due_date ASC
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
                concept_count: concept_count
            } END
        ) AS assignments
        OPTIONAL MATCH (m)-[:HAS_RESOURCE]->(r:LMSResource)
        OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, assignments, r, count(DISTINCT ch) AS chunk_count
        ORDER BY r.title ASC
        WITH m, assignments, collect(
            CASE WHEN r IS NOT NULL THEN {
                resource_id: r.resource_id,
                title: r.title,
                resource_type: r.resource_type,
                url: r.url,
                material_kind: r.material_kind,
                processed_at: r.processed_at,
                process_error: r.process_error,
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

    standalone_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE NOT EXISTS {
            MATCH (m:LMSModule)-[:HAS_ITEM|HAS_ASSIGNMENT]->(a)
        }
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

    return {"course": course, "modules": modules, "standalone_assignments": standalone}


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
