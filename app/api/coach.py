"""Study Coach API — graph-aware tutor signals.

Surfaces three things to the dashboard + study_coach agent:

  GET /api/coach/weaknesses
      Concepts where the student is graded below threshold (default 75%).
      Joins :LMSAssignment.submission_score → :LMSConcept → :Concept and
      averages percent-correct across every assignment that mentions the
      concept.

  GET /api/coach/concept/{name}
      Full picture of one concept across the student's whole journey:
      every course that covers it, every assignment that mentions it,
      and the student's score on each.

  GET /api/coach/cross-course
      Concepts that appear in 2+ of the student's courses (the "this
      idea is everywhere" hooks the coach uses to draw connections).

Used by the study_coach agent + a "weak spots" panel on the dashboard.
"""

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_neo4j

router = APIRouter()


def _student_email(request: Request) -> str:
    return (
        request.headers.get("X-Student-Email")
        or get_session_email(request)
    )


@router.get("/coach/weaknesses")
async def weaknesses(request: Request, threshold: float = 75.0, limit: int = 15):
    """Concepts where the student's average grade is < threshold percent.

    Average is computed across every :LMSAssignment with a numeric score
    that MENTIONS the concept's :LMSConcept, then rolled up to the global
    :Concept node so cross-course evidence stacks.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        rows = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
                  (lc:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
            WHERE a.submission_score IS NOT NULL
              AND coalesce(a.points_possible, a.points, 0) > 0
            WITH g, a,
                 (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
            WITH g, count(DISTINCT a) AS asg_count, avg(pct) AS avg_pct,
                 collect(DISTINCT {title: a.title, course_lms_id: a.course_lms_id,
                                   score: a.submission_score,
                                   points: coalesce(a.points_possible, a.points)})[..6] AS samples
            WHERE asg_count >= 1 AND avg_pct < $threshold
            RETURN g.name AS concept,
                   round(avg_pct * 10) / 10.0 AS avg_pct,
                   asg_count, samples,
                   g.course_count AS course_count,
                   g.mention_count AS mention_count
            ORDER BY avg_pct ASC, asg_count DESC
            LIMIT $limit
            """,
            email=email, threshold=float(threshold), limit=int(limit),
        ))
    return {
        "threshold": threshold,
        "weaknesses": [dict(r) for r in rows],
        "count": len(rows),
    }


@router.get("/coach/concept/{name}")
async def concept_detail(name: str, request: Request):
    """Everything we know about one concept across this student's courses."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        rec = s.run(
            """
            MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
            RETURN g.name AS name, g.mention_count AS mentions,
                   g.course_count AS course_count
            """,
            email=email, name=name,
        ).single()
        if not rec:
            raise HTTPException(404, f"Concept not found: {name}")

        courses = list(s.run(
            """
            MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
              <-[:CANONICALIZES_AS]-(:LMSConcept)<-[:COVERS]-(c:LMSCourse)
            RETURN DISTINCT c.lms_id AS lms_id, c.title AS title, c.code AS code
            ORDER BY c.title
            """,
            email=email, name=name,
        ))

        assignments = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})
              -[:MENTIONS]->(:LMSConcept)
              -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
            OPTIONAL MATCH (course:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
            RETURN DISTINCT a.lms_id AS lms_id, a.title AS title,
                   a.due_date AS due_date,
                   a.submission_score AS score,
                   coalesce(a.points_possible, a.points) AS out_of,
                   course.title AS course_title, course.lms_id AS course_lms_id
            ORDER BY a.due_date DESC
            LIMIT 50
            """,
            email=email, name=name,
        ))

        materials = list(s.run(
            """
            MATCH (m)-[:MENTIONS]->(:LMSConcept)
              -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
            WHERE m:LMSResource OR m:LMSAssignment
            RETURN DISTINCT m.title AS title, m.url AS url,
                   coalesce(m.html_url, m.url) AS link,
                   m.material_kind AS kind, m.summary AS summary
            LIMIT 25
            """,
            email=email, name=name,
        ))

    return {
        "concept": dict(rec),
        "courses": [dict(c) for c in courses],
        "assignments": [dict(a) for a in assignments],
        "materials": [dict(m) for m in materials],
    }


@router.get("/coach/cross-course")
async def cross_course(request: Request, min_courses: int = 2, limit: int = 25):
    """Concepts that appear in min_courses+ of the student's courses —
    the "this idea spans your whole semester" connections the coach draws."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        rows = list(s.run(
            """
            MATCH (g:Concept {student_email: $email})
            WHERE g.course_count >= $min_courses
            OPTIONAL MATCH (course:LMSCourse {student_email: $email})
              -[:COVERS]->(:LMSConcept)-[:CANONICALIZES_AS]->(g)
            WITH g, collect(DISTINCT course.title) AS courses
            RETURN g.name AS concept, g.course_count AS course_count,
                   g.mention_count AS mentions, courses
            ORDER BY g.course_count DESC, g.mention_count DESC
            LIMIT $limit
            """,
            email=email, min_courses=int(min_courses), limit=int(limit),
        ))
    return {
        "min_courses": min_courses,
        "concepts": [dict(r) for r in rows],
        "count": len(rows),
    }


@router.post("/coach/sync-grades")
async def trigger_grade_sync(request: Request):
    """Pull fresh grades for the current student from Canvas."""
    from app.sync.grade_sync import sync_student_grades
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return await sync_student_grades(email)
