"""Canvas LMS API — serves course/module/assignment/resource data from Neo4j graph."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.neo4j_driver import get_neo4j
from app.mongo import get_mongo_db

logger = logging.getLogger(__name__)
router = APIRouter()


class CanvasConnectRequest(BaseModel):
    canvas_url: str      # e.g. https://canvas.nyu.edu
    api_token: str       # Bearer token from Canvas Settings → Approved Integrations


@router.post("/canvas/connect")
async def canvas_connect(request: Request, body: CanvasConnectRequest):
    """Save a Canvas API token for the student.

    Student generates this from Canvas → Account → Settings → Approved Integrations → New Access Token.
    Token is stored in portal_sessions with token_type=bearer so lms_api_fetch uses it.
    Then triggers the Canvas agent to start crawling immediately.
    """
    student_email = _require_student(request)

    canvas_url = body.canvas_url.rstrip("/")
    if not canvas_url.startswith("http"):
        canvas_url = f"https://{canvas_url}"

    # Extract domain from URL
    from urllib.parse import urlparse
    parsed = urlparse(canvas_url)
    university_domain = request.session.get("university_domain") or parsed.netloc

    # Validate the token works before saving it
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{canvas_url}/api/v1/courses?per_page=1&enrollment_state=active",
                headers={"Authorization": f"Bearer {body.api_token}"},
            )
        if resp.status_code == 401:
            raise HTTPException(400, "Token is invalid or expired. Generate a new one in Canvas → Account → Settings.")
        if resp.status_code not in (200, 204):
            raise HTTPException(400, f"Canvas returned {resp.status_code}. Check the Canvas URL is correct.")
    except httpx.ConnectError:
        raise HTTPException(400, "Could not reach Canvas. Check the URL is correct (e.g. https://canvas.nyu.edu).")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Validation error: {e}")

    # Store in portal_sessions with token_type=bearer
    db = get_mongo_db()
    now = datetime.now(timezone.utc)
    await db.portal_sessions.update_one(
        {"student_email": student_email, "university_domain": university_domain},
        {
            "$set": {
                "student_email": student_email,
                "university_domain": university_domain,
                "portal_url": canvas_url,
                "access_token": body.api_token,
                "token_type": "bearer",
                "captured_at": now,
                "expires_at": None,  # Bearer tokens don't expire unless revoked
                "status": "active",
                "cookies": [],       # No cookies needed when using Bearer token
            }
        },
        upsert=True,
    )

    # Trigger canvas crawl immediately
    from app.config import settings
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": f"Canvas token is ready. Portal URL: {canvas_url}. Student: {student_email}. Start crawling immediately — lms_detect, then full API crawl of all courses, modules, assignments, and resources.",
                    "student_email": student_email,
                    "agent": "canvas_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"Canvas crawl trigger failed: {e}")

    return {"connected": True, "canvas_url": canvas_url, "crawling": True}


@router.get("/canvas/connection")
async def canvas_connection_status(request: Request):
    """Check if the student has a Canvas connection configured."""
    student_email = _require_student(request)
    db = get_mongo_db()
    session = await db.portal_sessions.find_one(
        {"student_email": student_email, "token_type": "bearer", "status": "active"}
    )
    if session:
        return {
            "connected": True,
            "canvas_url": session.get("portal_url"),
        }
    return {"connected": False}


def _require_student(request: Request) -> str:
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


@router.get("/canvas/courses")
async def get_courses(request: Request):
    """Return all LMS courses for the student with summary counts."""
    student_email = _require_student(request)
    driver = get_neo4j()

    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
            WITH c,
                 count(DISTINCT a) AS assignment_count,
                 count(DISTINCT m) AS module_count,
                 min(CASE WHEN a.due_date IS NOT NULL AND a.due_date > toString(date()) THEN a.due_date END) AS next_due
            RETURN c.lms_id AS lms_id,
                   c.title AS title,
                   c.code AS code,
                   c.term AS term,
                   c.instructor AS instructor,
                   c.color AS color,
                   c.lms_url AS lms_url,
                   c.credits AS credits,
                   c.last_crawled_at AS last_crawled_at,
                   c.crawl_status AS crawl_status,
                   assignment_count,
                   module_count,
                   next_due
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
                "lms_id": r["lms_id"],
                "title": r["title"],
                "code": r["code"],
                "term": r["term"],
                "instructor": r["instructor"],
                "color": r["color"] or "#4A90D9",
                "lms_url": r["lms_url"],
                "credits": r["credits"],
                "last_crawled_at": last_crawled,
                "crawl_status": r["crawl_status"],
                "assignment_count": r["assignment_count"] or 0,
                "module_count": r["module_count"] or 0,
                "next_due": r["next_due"],
            })

    return {"courses": courses, "count": len(courses)}


@router.get("/canvas/course/{lms_id}")
async def get_course_detail(lms_id: str, request: Request):
    """Return full course: modules + assignments + resources."""
    student_email = _require_student(request)
    driver = get_neo4j()

    with driver.session() as session:
        # Course header
        r = session.run(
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

        # Modules with their assignments
        mod_result = session.run(
            """
            MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE]->(m:LMSModule)
            OPTIONAL MATCH (m)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WITH m, a ORDER BY a.due_date ASC
            WITH m, collect(
                CASE WHEN a IS NOT NULL THEN {
                    lms_id: a.lms_id,
                    title: a.title,
                    due_date: a.due_date,
                    points: a.points,
                    html_url: a.html_url,
                    description: a.description
                } END
            ) AS assignments
            RETURN m.lms_id AS lms_id, m.title AS title,
                   m.position AS position, m.state AS state,
                   m.unlock_date AS unlock_date,
                   [a IN assignments WHERE a IS NOT NULL] AS assignments
            ORDER BY m.position ASC
            """,
            lms_id=lms_id,
        )
        modules = [dict(r) for r in mod_result]

        # Assignments not in any module (standalone)
        standalone_result = session.run(
            """
            MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE NOT EXISTS { ()-[:HAS_ASSIGNMENT]->(a)<-[:HAS_MODULE]-() }
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.due_date AS due_date, a.points AS points,
                   a.html_url AS html_url, a.description AS description
            ORDER BY a.due_date ASC
            """,
            lms_id=lms_id,
        )
        standalone = [dict(r) for r in standalone_result]

    return {
        "course": course,
        "modules": modules,
        "standalone_assignments": standalone,
    }


@router.get("/canvas/assignment/{lms_id}/resources")
async def get_assignment_resources(lms_id: str, request: Request):
    """Return all resources attached to an assignment."""
    student_email = _require_student(request)
    driver = get_neo4j()

    with driver.session() as session:
        # Verify student owns this assignment
        a = session.run(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id: $lms_id})
            RETURN a.title AS title, a.description AS description,
                   a.due_date AS due_date, a.points AS points,
                   a.html_url AS html_url
            LIMIT 1
            """,
            email=student_email, lms_id=lms_id,
        ).single()

        if not a:
            raise HTTPException(404, "Assignment not found")

        assignment = dict(a)

        # Resources
        res_result = session.run(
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

    return {
        "assignment": assignment,
        "resources": resources,
    }


@router.get("/canvas/crawl-status")
async def get_crawl_status(request: Request):
    """Return crawl progress summary for the student."""
    student_email = _require_student(request)
    driver = get_neo4j()

    with driver.session() as session:
        result = session.run(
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
