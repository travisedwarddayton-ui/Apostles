"""Auth routes: login, OAuth callbacks, logout."""

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.auth import microsoft, google
from app.auth.detect import detect_provider
from app.config import settings
from app.store import upsert_student, detect_provider_for_domain

logger = logging.getLogger(__name__)


async def _trigger_canvas_crawl(student_email: str) -> None:
    """Fire the Canvas agent in the background — runs immediately after login."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": "Start crawling. Load the session, find the LMS, and retrieve 100% of all learning materials. Begin immediately and do not stop.",
                    "student_email": student_email,
                    "agent": "canvas_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"Canvas crawl trigger failed for {student_email}: {e}")

router = APIRouter()


@router.get("/login/{domain}")
async def login(domain: str, request: Request):
    """Initiate OAuth flow for a domain."""
    domain = domain.lower().strip()

    # Check Neo4j first, then MX lookup
    provider = detect_provider_for_domain(domain) or detect_provider(domain)
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=f"Could not detect email provider for {domain}.",
        )

    # Store state for callback
    import uuid
    state = f"{domain}:{provider}:{uuid.uuid4().hex}"
    request.session["oauth_state"] = state

    if provider == "microsoft":
        return RedirectResponse(microsoft.get_auth_url(state))
    else:
        return RedirectResponse(google.get_auth_url(state))


@router.get("/callback/microsoft")
async def callback_microsoft(code: str, state: str, request: Request, background_tasks: BackgroundTasks):
    """Handle Microsoft OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    parts = state.split(":")
    domain, provider = parts[0], parts[1]

    tokens = await microsoft.exchange_code(code)
    profile = await microsoft.get_user_profile(tokens["access_token"])

    email = profile.get("mail") or profile.get("userPrincipalName")
    name = profile.get("displayName", email.split("@")[0])
    expires_in = tokens.get("expires_in", 3600)
    expires_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + expires_in, tz=timezone.utc
    ).isoformat()

    upsert_student(
        email=email,
        name=name,
        domain=domain,
        provider=provider,
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        token_expires_at=expires_at,
    )

    request.session["student_email"] = email
    request.session.pop("oauth_state", None)
    background_tasks.add_task(_trigger_canvas_crawl, email)
    return RedirectResponse("/dashboard")


@router.get("/callback/google")
async def callback_google(code: str, state: str, request: Request, background_tasks: BackgroundTasks):
    """Handle Google OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    parts = state.split(":")
    domain, provider = parts[0], parts[1]

    tokens = await google.exchange_code(code)
    profile = await google.get_user_profile(tokens["access_token"])

    email = profile["email"]
    name = profile.get("name", email.split("@")[0])
    expires_in = tokens.get("expires_in", 3600)
    expires_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + expires_in, tz=timezone.utc
    ).isoformat()

    upsert_student(
        email=email,
        name=name,
        domain=domain,
        provider=provider,
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        token_expires_at=expires_at,
    )

    request.session["student_email"] = email
    request.session.pop("oauth_state", None)
    background_tasks.add_task(_trigger_canvas_crawl, email)
    return RedirectResponse("/dashboard")


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")
