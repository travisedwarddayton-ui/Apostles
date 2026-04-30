"""Brightspace LMS — serves course/module/assignment/resource data from Neo4j graph."""

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.neo4j_driver import get_neo4j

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

    driver = get_neo4j()
    with driver.session() as s:
        s.run(
            """
            MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
            SET ps.token_type    = 'bearer',
                ps.access_token  = $token,
                ps.portal_url    = $portal_url,
                ps.status        = 'active',
                ps.connected_at  = $now
            """,
            email=student_email,
            domain=university_domain,
            token=body.api_token,
            portal_url=portal_url,
            now=now,
        )
    return {"connected": True, "university_domain": university_domain}


@router.get("/brightspace/session-status")
async def brightspace_session_status(request: Request):
    """Check whether the student has a Brightspace session saved."""
    student_email = _require_student(request)
    driver = get_neo4j()
    with driver.session() as s:
        rec = s.run(
            """
            MATCH (ps:PortalSession {student_email: $email, status: 'active'})
            RETURN ps.portal_url AS portal_url, ps.university_domain AS domain
            LIMIT 1
            """,
            email=student_email,
        ).single()
    if rec:
        return {"connected": True, "portal_url": rec["portal_url"], "domain": rec["domain"]}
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
    driver = get_neo4j()
    with driver.session() as s:
        result = s.run(
            """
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
            """,
            email=student_email,
        )
        courses = []
        for r in result:
            last_crawled = r["last_crawled_at"]
            if hasattr(last_crawled, "iso_format"):
                last_crawled = last_crawled.iso_format()
            courses.append({
                "lms_id": r["lms_id"], "title": r["title"], "code": r["code"],
                "term": r["term"], "instructor": r["instructor"],
                "color": r["color"] or "#4A90D9", "lms_url": r["lms_url"],
                "credits": r["credits"], "description": r["description"],
                "last_crawled_at": last_crawled,
                "crawl_status": r["crawl_status"],
                "assignment_count": r["assignment_count"] or 0,
                "module_count": r["module_count"] or 0,
                "next_due": r["next_due"],
            })
    return {"courses": courses, "count": len(courses)}


@router.get("/brightspace/course/{lms_id}")
async def get_course_detail(lms_id: str, request: Request):
    student_email = _require_student(request)
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lms_id})
            RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
                   c.term AS term, c.instructor AS instructor,
                   c.color AS color, c.lms_url AS lms_url, c.credits AS credits
            """,
            email=student_email, lms_id=lms_id,
        ).single()
        if not r:
            raise HTTPException(404, "Course not found")
        course = dict(r)
        course["color"] = course.get("color") or "#4A90D9"

        # Pre-compute concept count per assignment via a sub-query so we can
        # render a "RAG-ready" indicator without a per-row round-trip.
        # Canvas crawler wires modules to assignments via HAS_ITEM (matches
        # the module_items API surface).  Older crawls may also have
        # HAS_ASSIGNMENT — accept both.
        mod_result = s.run(
            """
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
            """,
            lms_id=lms_id,
        )
        modules = [dict(r) for r in mod_result]

        standalone_result = s.run(
            """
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
            """,
            lms_id=lms_id,
        )
        standalone = [dict(r) for r in standalone_result]

    return {"course": course, "modules": modules, "standalone_assignments": standalone}


@router.get("/brightspace/assignment/{lms_id}/resources")
async def get_assignment_resources(lms_id: str, request: Request):
    student_email = _require_student(request)
    driver = get_neo4j()
    with driver.session() as s:
        a = s.run(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id: $lms_id})
            RETURN a.title AS title, a.description AS description,
                   a.due_date AS due_date, a.points AS points, a.html_url AS html_url
            LIMIT 1
            """,
            email=student_email, lms_id=lms_id,
        ).single()
        if not a:
            raise HTTPException(404, "Assignment not found")
        assignment = dict(a)

        res_result = s.run(
            """
            MATCH (a:LMSAssignment {lms_id: $lms_id})-[:HAS_RESOURCE]->(r:LMSResource)
            RETURN r.lms_id AS lms_id, r.title AS title, r.type AS type,
                   r.url AS url, r.content AS content,
                   r.file_size AS file_size, r.mime_type AS mime_type
            ORDER BY r.type ASC, r.title ASC
            """,
            lms_id=lms_id,
        )
        resources = [dict(r) for r in res_result]

    return {"assignment": assignment, "resources": resources}


@router.get("/brightspace/crawl-status")
async def get_crawl_status(request: Request):
    student_email = _require_student(request)
    driver = get_neo4j()
    with driver.session() as s:
        result = s.run(
            """
            MATCH (s:Student {email: $email})
            OPTIONAL MATCH (s)-[:ENROLLED_IN]->(c:LMSCourse)
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            OPTIONAL MATCH (a)-[:HAS_RESOURCE]->(r:LMSResource)
            RETURN count(DISTINCT c) AS courses,
                   count(DISTINCT a) AS assignments,
                   count(DISTINCT r) AS resources
            """,
            email=student_email,
        ).single()
        counts = {
            "courses": result["courses"] if result else 0,
            "assignments": result["assignments"] if result else 0,
            "resources": result["resources"] if result else 0,
        }
    return {"crawl_status": counts, "has_data": counts["courses"] > 0}
