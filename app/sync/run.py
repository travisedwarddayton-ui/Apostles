"""Core sync: fetch email + calendar, build semantic knowledge graph."""

import logging

from app.store import get_student_by_email, update_sync_status
from app.sync.email_sync import fetch_microsoft_emails, fetch_google_emails
from app.sync.calendar_sync import fetch_microsoft_calendar, fetch_google_calendar
from app.graph.builder import build_graph_from_sync

logger = logging.getLogger(__name__)


async def run_sync_for_student(email: str):
    """Fetch email + calendar and build semantic graph."""
    student = get_student_by_email(email)
    if not student or not student.get("access_token"):
        logger.error(f"No student or token for {email}")
        return

    provider = student["provider"]
    token = student["access_token"]

    update_sync_status(email, "syncing")

    try:
        # Fetch calendar
        if provider == "microsoft":
            cal_result = await fetch_microsoft_calendar(token)
            email_result = await fetch_microsoft_emails(token)
        else:
            cal_result = await fetch_google_calendar(token)
            email_result = await fetch_google_emails(token)

        logger.info(
            f"Fetched {len(email_result['messages'])} emails, "
            f"{len(cal_result['events'])} calendar events for {email}"
        )

        # Build semantic knowledge graph
        build_graph_from_sync(
            student_email=email,
            university_domain=student["domain"],
            emails=email_result["messages"],
            calendar_events=cal_result["events"],
        )

        update_sync_status(email, "complete")

    except Exception as e:
        logger.exception(f"Sync failed for {email}: {e}")
        update_sync_status(email, f"error: {str(e)[:200]}")
        raise
