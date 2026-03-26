"""OpenClaw client for triggering email + calendar extraction."""

import json
import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

OPENCLAW_URL = settings.openclaw_url if hasattr(settings, "openclaw_url") else "http://openclaw:18789"


async def trigger_email_sync(student_id: str, email: str, provider: str, access_token: str) -> dict:
    """Tell OpenClaw to sync a student's emails and write to Neo4j.

    Calls the email-to-graph skill with student context.
    """
    message = (
        f"Sync emails to graph for student.\n\n"
        f"Student ID: {student_id}\n"
        f"Email: {email}\n"
        f"Provider: {provider}\n"
        f"Access Token: {access_token}\n\n"
        f"Pull the last 30 days of emails from this account. "
        f"Extract all academic entities (courses, assignments, exams, grades) "
        f"and write them to Neo4j. Use student_id '{student_id}' on all nodes."
    )

    return await _send_to_openclaw(message)


async def trigger_calendar_sync(student_id: str, email: str, provider: str, access_token: str) -> dict:
    """Tell OpenClaw to sync a student's calendar and write to Neo4j.

    Calls the calendar-to-graph skill with student context.
    """
    message = (
        f"Sync calendar to graph for student.\n\n"
        f"Student ID: {student_id}\n"
        f"Email: {email}\n"
        f"Provider: {provider}\n"
        f"Access Token: {access_token}\n\n"
        f"Pull all calendar events for the current semester (next 6 months). "
        f"Extract courses, class sessions, exams, assignments, and generic events. "
        f"Write them to Neo4j. Use student_id '{student_id}' on all nodes. "
        f"Build dependency edges (DUE_BEFORE, DEPENDS_ON) after writing."
    )

    return await _send_to_openclaw(message)


async def trigger_full_sync(student_id: str, email: str, provider: str, access_token: str) -> dict:
    """Run both email and calendar sync for a student."""
    email_result = await trigger_email_sync(student_id, email, provider, access_token)
    calendar_result = await trigger_calendar_sync(student_id, email, provider, access_token)

    return {
        "email_sync": email_result,
        "calendar_sync": calendar_result,
    }


async def _send_to_openclaw(message: str) -> dict:
    """Send a message to OpenClaw's API and return the response."""
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                f"{OPENCLAW_URL}/api/v1/sessions/send",
                json={"message": message},
                headers={"Content-Type": "application/json"},
            )
            response.raise_for_status()
            return response.json()
    except httpx.ConnectError:
        logger.warning("OpenClaw not reachable — falling back to direct sync")
        return {"status": "openclaw_unavailable", "fallback": True}
    except Exception as e:
        logger.exception(f"OpenClaw request failed: {e}")
        return {"status": "error", "detail": str(e)}
