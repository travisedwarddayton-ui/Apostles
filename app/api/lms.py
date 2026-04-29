"""LMS info + knowledge endpoints.

  - GET  /api/lms/info             → student's LMS platform shape
  - POST /api/lms/extract          → kick off the material-extractor sweep
  - GET  /api/lms/course/{id}/concepts → concept cloud + summaries for a course
"""

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.auth_utils import get_session_email
from app.lms_config import lms_for_university
from app.neo4j_driver import get_neo4j

router = APIRouter()


def _student_email(request: Request) -> str:
    return (
        request.headers.get("X-Student-Email")
        or get_session_email(request)
    )


@router.get("/lms/info")
async def lms_info(request: Request):
    """Return the LMS platform info for the current student.

    Reads the Student's university_domain from Neo4j and resolves it via the
    Python-side LMS_BY_UNIVERSITY table. Returns a stable shape the dashboard
    can render without conditionals.
    """
    email = get_session_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        rec = s.run(
            "MATCH (st:Student {email: $email}) RETURN st.university_domain AS d",
            email=email,
        ).single()
    domain = rec["d"] if rec else None
    info = lms_for_university(domain)
    return {
        "type": info["type"],
        "domain": info["domain"],
        "url": info["url"],
        "label": info["label"],
        "apiBase": info["api_base"],
        "universityDomain": domain,
    }


@router.post("/lms/extract")
async def trigger_extract(request: Request, background: BackgroundTasks,
                          limit: int = 30, course_lms_id: str | None = None):
    """Kick off the material-extractor sweep for the current student.

    Runs in the background — fetch, parse, chunk, embed (Jina), and run
    Qwen 3.6 27B for summary/concepts/prerequisites.  Idempotent: only
    untouched :LMSResource rows are processed.
    """
    from app.sync.material_extractor import run_sweep

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    async def _run():
        try:
            from app.config import settings
            await run_sweep(
                student_email=email,
                course_lms_id=course_lms_id,
                limit=limit,
                concurrency=2,
                fastapi_url="http://localhost:8000",
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).exception("material_extractor sweep failed: %s", e)

    background.add_task(_run)
    return {"ok": True, "scheduled_for": email, "limit": limit, "course_lms_id": course_lms_id}


@router.post("/lms/assignment/{lms_id}/process")
async def process_assignment(lms_id: str, request: Request):
    """Synchronously process a single assignment.  Fetches the Canvas
    assignment page with cookies, parses it, runs Qwen, writes concepts
    + summary to the LMSAssignment node.  Returns when done (~30s)."""
    from app.sync.material_extractor import process_one_assignment
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return await process_one_assignment(
        student_email=email, lms_id=lms_id,
        fastapi_url="http://localhost:8000",
    )


@router.post("/lms/auto-schedule")
async def trigger_auto_schedule(request: Request, background: BackgroundTasks,
                                lookahead_days: int = 30):
    """Run the semantic-study-calendar auto-populator for the current student.

    Reads :LMSAssignment + their MENTIONS-linked :LMSConcepts, scores each
    by importance (points, due-date proximity, concept centrality), groups
    overlapping concepts into clusters, and writes :StudyBlock nodes the
    calendar week view renders.  Idempotent — wipes auto-generated blocks
    first, manual blocks survive.
    """
    from app.sync.study_scheduler import auto_populate

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    # Run inline rather than background — the scheduler is fast (<1s for
    # ~100 assignments) and the student deserves an immediate "30 blocks
    # created" toast.
    result = auto_populate(email, lookahead_days=lookahead_days)
    return {"ok": True, **result}


@router.get("/lms/assignment/{lms_id}/insights")
async def assignment_insights(lms_id: str, request: Request):
    """Per-assignment enriched view: Qwen-extracted summary + concepts +
    prerequisites + objectives, plus the same insights for every linked
    resource so the dashboard can render a single "study this" panel.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        asg = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})
            RETURN a.lms_id AS lms_id, a.title AS title, a.html_url AS html_url,
                   a.points AS points, a.due_date AS due_date,
                   a.description AS description,
                   a.summary AS summary, a.material_kind AS kind,
                   a.prerequisites AS prerequisites,
                   a.learning_objectives AS objectives,
                   a.processed_at AS processed_at
            """,
            email=email, lid=lms_id,
        ).single()
        if not asg:
            raise HTTPException(404, "Assignment not found")

        concepts = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})-[:MENTIONS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description,
                   k.mention_count AS mentions
            ORDER BY k.mention_count DESC, k.name
            """,
            email=email, lid=lms_id,
        ))

        resources = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})-[:HAS_RESOURCE]->(r:LMSResource)
            OPTIONAL MATCH (r)-[:MENTIONS]->(k:LMSConcept)
            WITH r, collect(DISTINCT k.name) AS concept_names
            RETURN r.resource_id AS id, r.title AS title, r.url AS url,
                   r.resource_type AS resource_type,
                   r.summary AS summary, r.material_kind AS kind,
                   r.prerequisites AS prerequisites,
                   r.learning_objectives AS objectives,
                   r.processed_at AS processed_at,
                   r.process_error AS process_error,
                   concept_names
            ORDER BY r.title
            """,
            email=email, lid=lms_id,
        ))

    return {
        "assignment": dict(asg),
        "concepts": [dict(c) for c in concepts],
        "resources": [dict(r) for r in resources],
        "counts": {
            "concepts": len(concepts),
            "resources": len(resources),
            "resources_processed": sum(1 for r in resources if r["processed_at"]),
        },
    }


@router.get("/lms/course/{course_lms_id}/concepts")
async def course_concepts(course_lms_id: str, request: Request):
    """Return the semantic-understanding payload for one course:
    concept cloud (with mention counts), per-material summaries, and
    aggregated prerequisites/objectives."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        course = s.run(
            "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
            "RETURN c.title AS title, c.code AS code",
            email=email, cid=course_lms_id,
        ).single()
        if not course:
            raise HTTPException(404, "Course not found")

        concepts = list(s.run(
            """
            MATCH (c:LMSCourse {student_email: $email, lms_id: $cid})-[:COVERS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description,
                   k.mention_count AS mentions
            ORDER BY k.mention_count DESC, k.name
            """,
            email=email, cid=course_lms_id,
        ))

        materials = list(s.run(
            """
            MATCH (c:LMSCourse {student_email: $email, lms_id: $cid})
              -[:HAS_RESOURCE|HAS_ASSIGNMENT*1..2]->(m)
            WHERE m.processed_at IS NOT NULL AND m.summary IS NOT NULL
            RETURN coalesce(m.title, m.name) AS title, m.url AS url,
                   m.summary AS summary, m.material_kind AS kind,
                   m.prerequisites AS prerequisites,
                   m.learning_objectives AS objectives
            ORDER BY m.material_kind, title
            """,
            email=email, cid=course_lms_id,
        ))

    return {
        "course": dict(course),
        "concepts": [dict(c) for c in concepts],
        "materials": [dict(m) for m in materials],
        "counts": {
            "concepts": len(concepts),
            "materials_processed": len(materials),
        },
    }
