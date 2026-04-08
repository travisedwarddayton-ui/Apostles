"""Shared authentication helpers.

Works for both portal-based sessions (MongoDB) and OAuth sessions (Neo4j).
"""

from fastapi import HTTPException, Request

from app.store import get_student_by_email


def get_session_email(request: Request) -> str:
    """Get the student email from the request.

    Checks (in order):
    1. X-Student-Email header (internal service-to-service calls)
    2. Session cookie (browser requests)
    """
    header = request.headers.get("X-Student-Email")
    if header:
        return header
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    return email


def get_current_student(request: Request) -> dict:
    """Get the current student as a dict with at minimum {email}.

    Tries Neo4j first (OAuth users), then falls back to a minimal dict
    from the session (portal users). Portal user profiles live in MongoDB
    but we don't do an async lookup here — the email is enough for most
    endpoints. Use get_session_email() when you only need the email.
    """
    email = get_session_email(request)

    # Try Neo4j (OAuth-based login)
    student = get_student_by_email(email)
    if student:
        return student

    # Fall back to session data (portal-based login)
    domain = request.session.get("university_domain", "")
    return {
        "email": email,
        "name": email.split("@")[0],
        "domain": domain,
        "provider": "portal",
        "sync_status": "active",
    }
