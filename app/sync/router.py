"""Sync routes: trigger sync, check status."""

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, HTTPException, Request

from app.store import get_student_by_email

router = APIRouter()


def get_current_student(request: Request) -> dict:
    """Get the currently logged-in student from session."""
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(status_code=401, detail="Student not found")
    return student


@router.get("/status")
async def sync_status(request: Request):
    student = get_current_student(request)
    return {
        "email": student["email"],
        "last_sync": student.get("last_sync_at"),
        "status": student.get("sync_status", "never_synced"),
    }


@router.post("/trigger")
async def trigger_sync(request: Request):
    student = get_current_student(request)
    from app.sync.run import run_sync_for_student
    await run_sync_for_student(student["email"])
    return {"status": "sync_complete"}


@router.post("/mine")
async def trigger_mining(request: Request):
    """Trigger email mining pipeline for the current student."""
    student = get_current_student(request)
    from app.mining.email_miner import run_mining_for_student
    result = await run_mining_for_student(student["email"])
    return result


@router.post("/run-gds")
async def trigger_gds(request: Request):
    """Trigger GDS algorithms for the current student."""
    student = get_current_student(request)
    from app.mining.gds_runner import run_gds_for_student
    result = run_gds_for_student(student["email"])
    return result


@router.post("/scrape-catalog")
async def scrape_catalog(request: Request):
    """Trigger NYU course catalog scrape and DAG build."""
    from app.syllabus.nyu_catalog import scrape_nyu_catalog
    from app.syllabus.dag_builder import build_prerequisite_dag
    catalog_result = await scrape_nyu_catalog()
    dag_stats = build_prerequisite_dag()
    return {"catalog": catalog_result, "dag": dag_stats}


@router.post("/extract-content")
async def trigger_extract_content(request: Request, background_tasks: BackgroundTasks,
                                  student_email: str | None = None,
                                  course_lms_id: str | None = None):
    """Spawn ContentExtractor LangGraph for the caller (or specified student).
    Downloads each :LMSResource, parses it, chunks, embeds, runs Qwen for
    concepts, writes :LMSChunk + :LMSConcept nodes back to Falkor."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.content_extractor_graph import enqueue_content_extractor
    background_tasks.add_task(enqueue_content_extractor, email, course_lms_id)
    return {"queued": True, "student_email": email, "course_lms_id": course_lms_id}


@router.post("/study-coach")
async def trigger_study_coach(request: Request, background_tasks: BackgroundTasks,
                              student_email: str | None = None,
                              horizon_days: int = 14):
    """Spawn StudyCoach LangGraph for the caller (or specified student).
    Reads grades + concepts + upcoming assignments, persists a prioritised
    study plan to (:Student).study_plan."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.study_coach_graph import enqueue_study_coach
    background_tasks.add_task(enqueue_study_coach, email, horizon_days)
    return {"queued": True, "student_email": email, "horizon_days": horizon_days}


@router.post("/detect-syllabi")
async def trigger_detect_syllabi(request: Request, background_tasks: BackgroundTasks,
                                 student_email: str | None = None,
                                 use_llm: bool = False):
    """Spawn SyllabusDetector LangGraph for the caller (or specified student).
    Heuristic cascade (title → module → filename → position [→ optional LLM])
    over every :LMSResource; persists kind='syllabus' on the winner per course.
    Unblocks /syllabus/list which would otherwise show "no syllabus detected"
    for courses whose syllabus lives under a non-obvious module name."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.syllabus_detector_graph import enqueue_syllabus_detector
    background_tasks.add_task(enqueue_syllabus_detector, email, use_llm=use_llm)
    return {"queued": True, "student_email": email, "use_llm": use_llm}


@router.get("/extraction-status")
async def extraction_status(request: Request,
                            student_email: str | None = None):
    """Cheap probe — how many :LMSResource still need ContentExtractor.
    Used by the dashboard to show "X of Y materials extracted" and by
    the PostAuthSync chain to decide whether to skip the expensive sweep
    on repeat logins (one-time-sync gate)."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.neo4j_driver import get_student_graph
    g = get_student_graph(email)
    total = g.query(
        "MATCH (c:LMSCourse {student_email: $email})-[:HAS_MODULE*1..3]->(:LMSModule)"
        "-[:HAS_ITEM]->(r:LMSResource) WHERE r.url IS NOT NULL AND r.url <> \"\" "
        "RETURN count(DISTINCT r)",
        {"email": email},
    ).result_set
    done = g.query(
        "MATCH (c:LMSCourse {student_email: $email})-[:HAS_MODULE*1..3]->(:LMSModule)"
        "-[:HAS_ITEM]->(r:LMSResource) WHERE r.processed_at IS NOT NULL "
        "RETURN count(DISTINCT r)",
        {"email": email},
    ).result_set
    chunks = g.query(
        "MATCH (ch:LMSChunk) RETURN count(ch)",
        {},
    ).result_set
    concepts = g.query(
        "MATCH (k:LMSConcept {student_email: $email}) RETURN count(k)",
        {"email": email},
    ).result_set
    t = int(total[0][0]) if total and total[0] else 0
    d = int(done[0][0]) if done and done[0] else 0
    return {
        "student_email": email,
        "resources_total": t,
        "resources_extracted": d,
        "resources_pending": max(0, t - d),
        "extraction_complete": (t > 0 and d >= t),
        "chunks_total": int(chunks[0][0]) if chunks and chunks[0] else 0,
        "concepts_total": int(concepts[0][0]) if concepts and concepts[0] else 0,
    }
