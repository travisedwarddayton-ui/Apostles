"""Core sync logic: use OpenClaw for extraction, fallback to direct API."""

import uuid
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.student import Student
from app.models.university import University
from app.models.sync_state import SyncState

logger = logging.getLogger(__name__)


async def run_sync_for_student(student_id: uuid.UUID, db: AsyncSession):
    """Run email + calendar sync for a student via OpenClaw."""
    result = await db.execute(
        select(Student, University)
        .join(University, Student.university_id == University.id)
        .where(Student.id == student_id)
    )
    row = result.one_or_none()
    if not row:
        return
    student, university = row

    if not student.access_token:
        return

    # Get or create sync state
    state_result = await db.execute(
        select(SyncState).where(SyncState.student_id == student.id)
    )
    sync_state = state_result.scalar_one_or_none()
    if not sync_state:
        sync_state = SyncState(student_id=student.id, status="syncing")
        db.add(sync_state)
        await db.flush()

    sync_state.status = "syncing"
    await db.commit()

    try:
        # Try OpenClaw first
        from app.sync.openclaw_client import trigger_full_sync

        openclaw_result = await trigger_full_sync(
            student_id=str(student.id),
            email=student.email,
            provider=university.provider,
            access_token=student.access_token,
        )

        if openclaw_result.get("fallback"):
            # OpenClaw unavailable — use direct API sync
            logger.info(f"OpenClaw unavailable, using direct sync for {student.email}")
            await _direct_sync(student, university, sync_state)
        else:
            logger.info(f"OpenClaw sync complete for {student.email}")

        # Update sync state
        now = datetime.now(timezone.utc)
        sync_state.last_email_sync = now
        sync_state.last_calendar_sync = now
        sync_state.status = "complete"
        student.last_sync_at = now
        await db.commit()

    except Exception as e:
        sync_state.status = f"error: {str(e)[:200]}"
        await db.commit()
        raise


async def _direct_sync(student: Student, university: University, sync_state: SyncState):
    """Fallback: direct API sync when OpenClaw is unavailable."""
    from app.sync.email_sync import fetch_microsoft_emails, fetch_google_emails
    from app.sync.calendar_sync import fetch_microsoft_calendar, fetch_google_calendar
    from app.graph.builder import build_graph_from_sync

    if university.provider == "microsoft":
        email_result = await fetch_microsoft_emails(
            student.access_token, sync_state.email_delta_link
        )
        calendar_result = await fetch_microsoft_calendar(
            student.access_token, sync_state.calendar_delta_link
        )
        sync_state.email_delta_link = email_result.get("delta_link")
        sync_state.calendar_delta_link = calendar_result.get("delta_link")
    else:
        email_result = await fetch_google_emails(
            student.access_token, sync_state.email_delta_link
        )
        calendar_result = await fetch_google_calendar(
            student.access_token, sync_state.calendar_delta_link
        )
        sync_state.email_delta_link = email_result.get("page_token")
        sync_state.calendar_delta_link = calendar_result.get("sync_token")

    build_graph_from_sync(
        student_id=str(student.id),
        university_domain=university.domain,
        emails=email_result["messages"],
        calendar_events=calendar_result["events"],
    )
