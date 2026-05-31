"""/api/sync — student-triggered, idempotent re-ingestion of LMS content.

This endpoint exists because the initial post-auth crawl sometimes
returns partial data: a course's announcements + grades come back but
its modules / resource items don't, leaving the graph with a course
shell and no enriched content. Re-running the same pipeline often
fills the gap (transient LMS rate-limiting, expired session retried,
etc.). The pipeline is MERGE-based throughout so re-runs are safe:
same student, same LMS state → same graph.

Pipeline (same as post_auth_graph's follow-ups):
  1. CourseAgent (TS service) /session/sync-courses
       — re-walks modules, assignments, announcements, grades, syllabus
  2. SyllabusDetector (heuristic, fast)
  3. ContentExtractor — downloads + chunks + embeds + Qwen-classifies
     resources that still have processed_at IS NULL
  4. SyllabusDetector (LLM pass, slow)
  5. StudyCoach — needs :LMSConcept rows from step 3

The endpoint returns immediately; work runs as a background task.
Idempotency tracking: each sync writes Student.last_sync_at so the
dashboard can debounce auto-triggers.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.auth_utils import get_session_email
from app.config import settings
from app.lms_config import lms_for_university
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = (request.headers.get("X-Student-Email")
             or get_session_email(request))
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _lms_session_expired(graph) -> bool:
    """True if the Brightspace portal session is past its expiry (or already
    flagged dead).  A live sync only ever fails *silently* with all-zero counts
    when the session has lapsed, so the status endpoint checks the stored
    PortalSession directly — otherwise the dashboard shows a re-sync button
    that can never succeed instead of a 'reconnect' prompt."""
    try:
        res = graph.query(
            """
            MATCH (p:PortalSession)
            WHERE toLower(coalesce(p.portal_name,'')) CONTAINS 'brightspace'
               OR toLower(coalesce(p.portal_name,'')) CONTAINS 'd2l'
            RETURN p.status AS status, p.expires_at AS expires_at
            """)
    except Exception:
        return False
    rows = res.result_set or []
    if not rows:
        return False
    now = datetime.now(timezone.utc)
    for status, expires_at in rows:
        if (status or "").lower() in ("session_expired", "session_invalid",
                                      "expired", "invalid"):
            return True
        if expires_at:
            try:
                exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= now:
                    return True
            except (ValueError, TypeError):
                continue
    return False


async def _run_full_sync(email: str) -> None:
    """The post-auth course-graph + content-extractor + study-coach
    follow-up flow, run on demand. Logs and writes Student.last_sync_at
    when done; never raises (errors logged + persisted to Student node)."""
    from app.sync.content_extractor_graph import enqueue_content_extractor
    from app.sync.study_coach_graph import enqueue_study_coach
    from app.sync.syllabus_detector_graph import enqueue_syllabus_detector

    started_at = datetime.now(timezone.utc).isoformat()
    domain = email.split("@", 1)[-1]
    lms = lms_for_university(domain) or {}
    portal_base_url = lms.get("url")
    platform = (lms.get("type") or "unknown").lower()
    if platform == "brightspace":
        platform = "d2l"

    summary: dict = {"started_at": started_at}
    try:
        if not portal_base_url or platform == "unknown":
            summary["status"] = "no_lms_config"
            summary["reason"] = f"no LMS dispatch entry for {domain}"
        else:
            async with httpx.AsyncClient(timeout=900.0) as client:
                r = await client.post(
                    f"{settings.agent_service_url}/session/sync-courses",
                    json={
                        "student_email": email,
                        "university_domain": domain,
                        "portal_base_url": portal_base_url,
                        "platform": platform,
                    },
                )
                r.raise_for_status()
                data = r.json()
            outcome = (data.get("outcome") or {})
            outcome_kind = outcome.get("kind") or ""
            summary["sync_courses"] = {
                "courses": data.get("courses_count", 0),
                "assignments": data.get("assignments_count", 0),
                "announcements": data.get("announcements_count", 0),
                "grades": data.get("grades_count", 0),
                "outcome_kind": outcome_kind,
            }
            # Session_expired is a USER-actionable error — they need to
            # re-authenticate to Brightspace/Canvas. Stop the pipeline
            # here so we don't waste 10 minutes running content_extractor
            # against a graph that wasn't updated.
            if outcome_kind == "session_expired":
                summary["status"] = "session_expired"
                summary["reason"] = "LMS session expired — student must re-authenticate"
                summary["finished_at"] = datetime.now(timezone.utc).isoformat()
                _persist_sync_status(email, summary)
                return
            # Heuristic syllabus tag (no LLM)
            try:
                await enqueue_syllabus_detector(email, use_llm=False)
            except Exception:
                logger.exception("syllabus_detector (heuristic) failed")
            # Slow chunk + concept extraction.  retry_failed=True: a
            # student-triggered re-sync is exactly when to retry materials
            # a dead session or transient error left empty last time.
            try:
                await enqueue_content_extractor(student_email=email,
                                                retry_failed=True)
            except Exception:
                logger.exception("content_extractor failed")
            # Second syllabus pass against newly-chunked text
            try:
                await enqueue_syllabus_detector(email, use_llm=True)
            except Exception:
                logger.exception("syllabus_detector (llm) failed")
            # Study coach — needs :LMSConcept from the extractor
            try:
                await asyncio.sleep(15)
                await enqueue_study_coach(student_email=email)
            except Exception:
                logger.exception("study_coach failed")
            summary["status"] = "ok"
    except httpx.HTTPStatusError as e:
        summary["status"] = "http_error"
        summary["reason"] = f"{e.response.status_code}: {e.response.text[:200]}"
        logger.warning("[sync/_run_full_sync] http %s: %s", e.response.status_code, e.response.text[:200])
    except Exception as e:
        summary["status"] = "failed"
        summary["reason"] = str(e)[:300]
        logger.exception("[sync/_run_full_sync] failed: %s", e)

    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    _persist_sync_status(email, summary)


def _persist_sync_status(email: str, summary: dict) -> None:
    """Idempotent write of sync status to the Student node. Called from
    both the success and the session-expired short-circuit paths."""
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.last_sync_at = $now,
                s.last_sync_status = $status,
                s.last_sync_summary = $summary
            """,
            {
                "email": email,
                "now": summary["finished_at"],
                "status": summary.get("status", "unknown"),
                "summary": str(summary)[:1500],
            },
        )
    except Exception:
        logger.exception("failed to write Student.last_sync_at")


@router.post("/sync/courses")
async def trigger_sync(request: Request, background_tasks: BackgroundTasks):
    """Fire-and-forget course re-ingestion for the current student.

    Returns immediately with the started_at timestamp. Idempotent —
    the entire pipeline is MERGE-based, so re-running on the same LMS
    state produces the same graph state.

    Frontend should poll GET /api/sync/courses to observe progress.
    """
    email = _student_email(request)
    now = datetime.now(timezone.utc).isoformat()
    # Stamp 'last_sync_started_at' synchronously so a follow-up GET
    # immediately sees that a sync is in-flight (the BackgroundTasks
    # runner may not start for a moment).
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.last_sync_started_at = $now,
                s.last_sync_status = 'running'
            """,
            {"email": email, "now": now},
        )
    except Exception:
        logger.exception("failed to stamp last_sync_started_at")
    background_tasks.add_task(_run_full_sync, email)
    return {
        "ok": True,
        "queued": True,
        "started_at": now,
        "student_email": email,
    }


@router.patch("/me/name")
async def set_my_name(request: Request):
    """Idempotent self-service name setter. Until the CourseAgent's
    profile-fetch lands the real LMS name onto Student.profile_full_name,
    students whose name we couldn't resolve see their email prefix
    ('ksm6079') in the dock pill. This endpoint lets them set their own.

    Writes `s.profile_preferred_name = $name` so it slots into the same
    precedence chain `app/main.py:dashboard` uses — the LMS-supplied
    `profile_full_name` still wins if it lands later.
    """
    email = _student_email(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name or len(name) > 80:
        raise HTTPException(400, "name required, ≤ 80 chars")
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.profile_preferred_name = $name,
                s.profile_preferred_name_set_at = $now
            """,
            {
                "email": email,
                "name": name,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception:
        logger.exception("set_my_name: graph write failed")
        raise HTTPException(500, "failed to save name")
    return {"ok": True, "name": name, "email": email}


@router.get("/sync/courses")
async def sync_status(request: Request):
    """Return the latest sync status for this student. Idempotent —
    purely reads Student node properties written by the pipeline.

    Used by the dashboard to:
      • show 'syncing…' chip while a re-ingest is running
      • debounce auto-triggers (don't fire if a sync ran in last hour)
    """
    email = _student_email(request)
    try:
        graph = get_student_graph(email)
        res = graph.query(
            """
            MATCH (s:Student {email: $email})
            RETURN s.last_sync_at, s.last_sync_started_at,
                   s.last_sync_status, s.last_sync_summary
            """,
            {"email": email},
        )
    except Exception as e:
        logger.exception("sync_status: %s", e)
        return {"student_email": email, "status": "unknown"}
    # A dead LMS session beats any cached sync status: there is no point
    # showing "last synced 2h ago" when nothing can sync until the student
    # reconnects.  Surface it so the dashboard prompts re-authentication.
    if _lms_session_expired(graph) and (
            not res.result_set or res.result_set[0][2] != "running"):
        return {"student_email": email, "status": "session_expired"}
    if not res.result_set:
        return {"student_email": email, "status": "never"}
    finished_at, started_at, status, summary = res.result_set[0]
    if status == "session_expired":
        return {"student_email": email, "status": "session_expired",
                "started_at": started_at, "finished_at": finished_at}
    return {
        "student_email": email,
        "status": status or "unknown",
        "started_at": started_at,
        "finished_at": finished_at,
        "summary": summary,
    }
