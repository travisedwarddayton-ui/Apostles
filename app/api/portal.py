"""Portal login — coordinates headless browser login + session capture.

Frontend sends university + credentials → this endpoint tells the agent service
to use the headless browser to log in → captures cookies → stores session.
Then triggers the email agent to start discovery.
"""

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.config import settings
from app.mongo import get_mongo_db
from app.auth.detect import detect_provider
from app.store import detect_provider_for_domain

logger = logging.getLogger(__name__)
router = APIRouter()


class PortalLoginRequest(BaseModel):
    university_domain: str
    portal_url: str
    username: str
    password: str


@router.post("/portal/login")
async def portal_login(request: Request, body: PortalLoginRequest):
    """Log into a university portal via headless browser, capture cookies.

    Flow:
    1. Send credentials to agent service → headless browser login
    2. Agent service captures cookies → stores session in MongoDB
    3. Create/update student profile in MongoDB
    4. Trigger email agent to start discovery (async, non-blocking)
    5. Return success to frontend → redirect to dashboard
    """
    db = get_mongo_db()

    # If the domain uses Google or Microsoft OAuth, redirect to OAuth flow instead
    provider = detect_provider_for_domain(body.university_domain) or detect_provider(body.university_domain)
    if provider in ("google", "microsoft"):
        return {
            "success": False,
            "redirect_to_oauth": True,
            "oauth_url": f"/auth/login/{body.university_domain}",
            "provider": provider,
            "message": f"This university uses {provider.title()} — sign in with your {body.university_domain} account.",
        }

    # Step 1: Tell agent service to do the browser login
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/login",
                json={
                    "university_domain": body.university_domain,
                    "portal_url": body.portal_url,
                    "username": body.username,
                    "password": body.password,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Agent service unavailable. Please try again.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Portal login timed out. The portal may be slow.")

    if resp.status_code != 200:
        detail = "Login failed."
        try:
            data = resp.json()
            detail = data.get("error", detail)
        except Exception:
            pass
        raise HTTPException(resp.status_code, detail)

    login_result = resp.json()

    if not login_result.get("success"):
        raise HTTPException(
            401,
            login_result.get("error", "Could not log into the portal. Check your credentials."),
        )

    # Step 2: Create/update student profile
    student_email = f"{body.username}@{body.university_domain}"
    now = datetime.now(timezone.utc)

    await db.student_profiles.update_one(
        {"email": student_email},
        {
            "$set": {
                "email": student_email,
                "university_domain": body.university_domain,
                "portal_url": body.portal_url,
                "username": body.username,
                "last_login": now,
                "updated_at": now,
            },
            "$setOnInsert": {
                "created_at": now,
                "preferences": {},
                "onboarding_complete": False,
            },
        },
        upsert=True,
    )

    # Set session so dashboard recognizes the student
    request.session["student_email"] = student_email
    request.session["university_domain"] = body.university_domain

    # Email discovery will happen when the student first asks about email via chat.
    # Not triggered at login time — browser tools (OpenClaw) needed for scraping.

    return {
        "success": True,
        "student_email": student_email,
        "student_name": body.username,
        "university_domain": body.university_domain,
        "session_ttl_minutes": login_result.get("ttl_minutes", 0),
    }
