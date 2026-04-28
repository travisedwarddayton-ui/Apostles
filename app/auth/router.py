"""Auth routes: login, OAuth callbacks, logout."""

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


async def _post_login(
    student_email: str,
    university_domain: str,
    portal_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> None:
    """
    Runs in the background immediately after any login.
    Two sequential steps — both fire regardless of the other's success:

    1. Portal session capture:
       - If credentials are available (username + password captured from the login form
         before OAuth redirect), use headless Chromium to log into the university LMS
         directly (Microsoft Entra ID flow for NYU Brightspace).  wait_for_mfa=true means
         we block until the student approves the push notification on their phone — no
         browser tab opens, no separate action needed from the student.
       - If no credentials, fall back to /session/confirm which tries SSO on a fresh
         headless page (works when Azure AD session already exists in the login browser).

    2. Brightspace crawl — once session is captured (or pre-existing), the agent pulls
       100% of the student's LMS content.
    """
    # Step 1: capture portal session
    if username and password and portal_url:
        # Full headless login with credentials — blocks until MFA approved or timeout
        logger.info(f"[post-login] headless portal login for {student_email} ({university_domain})")
        try:
            async with httpx.AsyncClient(timeout=200.0) as client:
                resp = await client.post(
                    f"{settings.agent_service_url}/session/login",
                    json={
                        "university_domain": university_domain,
                        "portal_url": portal_url,
                        "username": username,
                        "password": password,
                        "wait_for_mfa": True,
                    },
                )
                result = resp.json()
                if result.get("success"):
                    logger.info(
                        f"[post-login] captured {result.get('portals_captured', 0)} "
                        f"portal sessions for {student_email}"
                    )
                elif result.get("mfa_timeout"):
                    logger.warning(f"[post-login] MFA timed out for {student_email} — crawl will proceed, may fail")
                else:
                    logger.warning(
                        f"[post-login] headless login failed for {student_email}: "
                        f"{result.get('error', 'unknown error')}"
                    )
        except Exception as e:
            logger.warning(f"[post-login] headless login error for {student_email}: {e}")
    else:
        # SSO-only fallback (no credentials saved)
        logger.info(f"[post-login] SSO confirm (no credentials) for {student_email}")
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{settings.agent_service_url}/session/confirm",
                    json={
                        "university_domain": university_domain,
                        "student_email": student_email,
                    },
                )
                result = resp.json()
                if result.get("success"):
                    logger.info(
                        f"[post-login] captured {result.get('portals_captured', 0)} "
                        f"portal sessions for {student_email}"
                    )
                else:
                    logger.info(
                        f"[post-login] SSO capture skipped for {student_email}: "
                        f"{result.get('message', 'no session available yet')}"
                    )
        except Exception as e:
            logger.info(f"[post-login] SSO capture error for {student_email}: {e}")

    # Step 2: trigger Brightspace crawl (runs regardless of step 1 outcome)
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        "Start crawling. Load the session, find the LMS, and retrieve "
                        "100% of all learning materials. Begin immediately and do not stop."
                    ),
                    "student_email": student_email,
                    "agent": "brightspace_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"[post-login] Brightspace crawl trigger failed for {student_email}: {e}")


router = APIRouter()


@router.get("/login/{domain}")
async def login(domain: str, request: Request):
    """Initiate OAuth flow for a domain."""
    domain = domain.lower().strip()

    provider = detect_provider_for_domain(domain) or detect_provider(domain)
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=f"Could not detect email provider for {domain}.",
        )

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
    domain = parts[0]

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
        provider="microsoft",
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        token_expires_at=expires_at,
    )

    request.session["student_email"] = email
    request.session.pop("oauth_state", None)

    # Retrieve portal credentials saved before the OAuth redirect (if any)
    portal_username = request.session.pop("portal_username", None)
    portal_password = request.session.pop("portal_password", None)
    portal_url = request.session.pop("portal_url", None)
    request.session.pop("portal_university_domain", None)

    background_tasks.add_task(_post_login, email, domain, portal_url, portal_username, portal_password)
    return RedirectResponse("/dashboard")


@router.get("/callback/google")
async def callback_google(code: str, state: str, request: Request, background_tasks: BackgroundTasks):
    """Handle Google OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    parts = state.split(":")
    domain = parts[0]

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
        provider="google",
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        token_expires_at=expires_at,
    )

    request.session["student_email"] = email
    request.session.pop("oauth_state", None)

    # Retrieve portal credentials saved before the OAuth redirect (if any)
    portal_username = request.session.pop("portal_username", None)
    portal_password = request.session.pop("portal_password", None)
    portal_url = request.session.pop("portal_url", None)
    request.session.pop("portal_university_domain", None)

    background_tasks.add_task(_post_login, email, domain, portal_url, portal_username, portal_password)
    return RedirectResponse("/dashboard")


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")
