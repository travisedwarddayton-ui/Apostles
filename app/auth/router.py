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
from app.neo4j_driver import get_student_graph
from app.store import upsert_student, detect_provider_for_domain
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)



def _record_mfa_pending(
    student_email: str,
    mfa_type: str | None,
    university_domain: str | None,
    message: str | None,
) -> None:
    """
    Stamp (or clear) MFA-pending state on the :Student node.
    Pass mfa_type=None to clear.  This is what GET /api/portal/mfa-status reads.
    """
    try:
        graph = get_student_graph(student_email)
        if mfa_type:
            result = graph.query(
                """
                MERGE (st:Student {email: $email})
                SET st.mfa_pending = true,
                    st.mfa_type = $mfa_type,
                    st.mfa_university_domain = $domain,
                    st.mfa_message = $message,
                    st.mfa_pending_at = $now
                """,
                {
                    "email": student_email,
                    "mfa_type": mfa_type,
                    "domain": university_domain,
                    "message": message,
                    "now": datetime.now(timezone.utc).isoformat(),
                },
            )
        else:
            result = graph.query(
                """
                MATCH (st:Student {email: $email})
                REMOVE st.mfa_pending, st.mfa_type, st.mfa_university_domain,
                       st.mfa_message, st.mfa_pending_at
                """,
                {"email": student_email},
            )
    except Exception as e:
        logger.warning(f"[mfa-pending] could not record state for {student_email}: {e}")



def _stamp_capture_state(student_email: str, *, started: bool = False, ready: bool = False) -> None:
    """
    Mark the headless-capture lifecycle on the :Student node.  /auth/finalizing
    polls /api/portal/finalize-status which combines this stamp with the
    mfa_pending flag and the existence of an active :PortalSession to decide
    when to redirect the student to the dashboard.
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        graph = get_student_graph(student_email)
        if started:
            result = graph.query(
                """
                MERGE (st:Student {email: $email})
                SET st.capture_started_at = $now
                REMOVE st.capture_ready_at, st.capture_failed_at, st.capture_failure_reason
                """,
                {"email": student_email, "now": now},
            )
        if ready:
            result = graph.query(
                """
                MATCH (st:Student {email: $email})
                SET st.capture_ready_at = $now
                """,
                {"email": student_email, "now": now},
            )
    except Exception as e:
        logger.warning(f"[capture-state] could not record for {student_email}: {e}")



def _stamp_capture_failed(student_email: str, reason: str) -> None:
    try:
        graph = get_student_graph(student_email)
        result = graph.query(
            """
            MATCH (st:Student {email: $email})
            SET st.capture_failed_at = $now, st.capture_failure_reason = $reason
            """,
            {
                "email": student_email,
                "now": datetime.now(timezone.utc).isoformat(),
                "reason": reason,
            },
        )
    except Exception as e:
        logger.warning(f"[capture-state] could not record failure for {student_email}: {e}")


async def _capture_portal_session(
    student_email: str,
    university_domain: str,
    portal_url: str | None,
    username: str | None,
    password: str | None,
) -> None:
    """
    Step 1 — Portal session capture via headless Chromium.

    Pushes (Okta Verify, Microsoft Authenticator) auto-complete from the student's
    phone, so we still wait_for_mfa for those.  SMS-code MFA cannot complete without
    the student typing the code — when /session/login returns `mfa_type='sms_code'`,
    we record the pending state on the Student node so the dashboard can render an
    SMS-code modal and POST the code back to /api/portal/sms-code.
    """
    if username and password and portal_url:
        logger.info(f"[post-login] headless portal login for {student_email} ({university_domain})")
        _stamp_capture_state(student_email, started=True)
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
                    _record_mfa_pending(student_email, None, None, None)
                    _stamp_capture_state(student_email, ready=True)
                elif result.get("mfa_pending") and result.get("mfa_type") == "sms_code":
                    logger.info(
                        f"[post-login] SMS MFA pending for {student_email} — "
                        f"finalizing page will prompt for the code"
                    )
                    _record_mfa_pending(
                        student_email,
                        mfa_type="sms_code",
                        university_domain=university_domain,
                        message=result.get("message", "Enter the SMS code sent to your phone."),
                    )
                    # capture_ready_at gets stamped by /api/portal/sms-code on success.
                elif result.get("mfa_timeout"):
                    logger.warning(f"[post-login] MFA timed out for {student_email}")
                    _record_mfa_pending(student_email, None, None, None)
                    _stamp_capture_failed(student_email, "MFA was not approved within 3 minutes.")
                else:
                    err = result.get("error", "unknown error")
                    logger.warning(f"[post-login] headless login failed for {student_email}: {err}")
                    _record_mfa_pending(student_email, None, None, None)
                    _stamp_capture_failed(student_email, err)
        except Exception as e:
            logger.warning(f"[post-login] headless login error for {student_email}: {e}")
            _stamp_capture_failed(student_email, str(e))
    else:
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



def _lookup_student_lms(student_email: str) -> tuple[dict, str | None]:
    """Read Student.university_domain from Neo4j and resolve LMS info.

    Returns (lms_info, university_domain).  Falls back to the unknown shape
    when the student or their university hasn't been mapped.
    """
    from app.neo4j_driver import get_student_graph
    from app.lms_config import lms_for_university

    graph = get_student_graph(student_email)
    result = graph.query(
        "MATCH (st:Student {email: $email}) RETURN st.university_domain AS d",
        {"email": student_email},
    )
    rec = first_dict(result)
    domain = rec[0] if rec else None
    return lms_for_university(domain), domain


async def _invoke_brightspace_crawl(student_email: str) -> None:
    """Step 2 — kick off LMS crawl with the student's specific LMS info."""
    lms, university_domain = _lookup_student_lms(student_email)
    lms_type = lms["type"]
    lms_url = lms["url"]
    api_base = lms["api_base"]

    if lms_type == "canvas":
        api_hint = (
            f"Use the Canvas REST API rooted at {api_base}.  "
            f"Start with GET {api_base}/courses?enrollment_state=active&per_page=100 "
            f"to list active courses, then for each course fetch /modules?include[]=items&per_page=100, "
            f"/assignments?per_page=100, /files?per_page=100, /pages?per_page=100, "
            f"/discussion_topics?per_page=100, and ?include[]=syllabus_body."
        )
    elif lms_type == "brightspace" or lms_type == "d2l":
        api_hint = (
            f"Use the D2L Brightspace REST API rooted at {api_base}.  "
            f"Start with GET {api_base}/enrollments/myenrollments/ to list courses."
        )
    elif lms_type == "blackboard":
        api_hint = (
            f"Use the Blackboard Learn REST API at {lms_url}/learn/api/public/v1.  "
            f"Start with /users/me/courses?limit=200."
        )
    elif lms_type == "moodle":
        api_hint = (
            f"Use the Moodle webservice at {lms_url}/webservice/rest/server.php with "
            f"core_enrol_get_users_courses."
        )
    else:
        api_hint = (
            f"Platform at {lms_url} is not auto-detected. Run lms_detect first to "
            f"identify it, then fall back to browser scraping if no API matches."
        )

    try:
        async with httpx.AsyncClient(timeout=None) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        f"Crawl the LMS for this student.\n\n"
                        f"**Student:** {student_email}\n"
                        f"**University:** {university_domain or 'unknown'}\n"
                        f"**LMS platform:** {lms_type}\n"
                        f"**LMS URL:** {lms_url}\n"
                        f"**LMS API base:** {api_base or '(none — use browser fallback)'}\n\n"
                        f"{api_hint}\n\n"
                        "Workflow: session_load → browser_set_cookies (if browser path) → "
                        "lms_api_fetch the courses index → for each course, fetch its modules, "
                        "assignments, files, pages, syllabus, and discussions → write everything "
                        "to Neo4j via lms_graph_write incrementally (course-by-course).  "
                        "If the portal session is not yet available, wait 30 seconds and retry "
                        "session_load up to 5 times — the headless capture may still be running. "
                        "Begin immediately and do not stop until every course is captured."
                    ),
                    "student_email": student_email,
                    "agent": "brightspace_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"[post-login] LMS crawl trigger failed for {student_email}: {e}")


async def _invoke_email_scrape(student_email: str) -> None:
    """Step 3 — kick off email scrape. Retries internally if no session is ready yet."""
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        "Sync this student's inbox now. Use session_load to retrieve "
                        "the captured authenticated browser session for this student. "
                        "If session_load returns no active session, wait 30 seconds and "
                        "retry up to 6 times — the portal capture is running concurrently "
                        "and may take a couple of minutes when MFA is required. "
                        "Once a session is available, follow the Portal Email Scraping "
                        "Workflow in your system prompt:\n"
                        "1) browser_set_cookies → browser_navigate to the webmail portal.\n"
                        "2) browser_extract the inbox list (subject/sender/date/snippet).\n"
                        "3) For EACH message in the list, browser_click the row to open "
                        "it, then call **browser_get_email_body** to capture the FULL "
                        "body (text + HTML).  Do NOT rely on browser_extract for the "
                        "body — Outlook/Gmail render bodies inside iframes that "
                        "browser_extract cannot see.\n"
                        "4) Persist the batch with email_store, including body_html.\n"
                        "Stop only if all retries are exhausted or the portal session is "
                        "explicitly invalid/expired."
                    ),
                    "student_email": student_email,
                    "agent": "email_agent",
                    "conversation_id": f"inbox-sync-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"[post-login] Email scrape trigger failed for {student_email}: {e}")


async def _post_login(
    student_email: str,
    university_domain: str,
    portal_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> None:
    """
    Runs in the background immediately after any login.

    - Brightspace crawl fires immediately and retries session_load itself, so the
      LMS sync starts as soon as a session is published (no need to wait on email).
    - Portal capture (Step 1) and email scrape (Step 3) are sequential because
      the email agent needs the cookies that capture publishes.
    """
    brightspace_task = asyncio.create_task(_invoke_brightspace_crawl(student_email))

    await _capture_portal_session(
        student_email, university_domain, portal_url, username, password,
    )
    await _invoke_email_scrape(student_email)

    # Make sure the LMS crawl invocation finishes before the background task ends,
    # so its errors get logged rather than swallowed by task GC.
    try:
        await brightspace_task
    except Exception as e:
        logger.warning(f"[post-login] brightspace task ended with: {e}")


router = APIRouter()


@router.get("/login/{domain}")
async def login(domain: str, request: Request):
    """Initiate OAuth flow for a domain."""
    domain = domain.lower().strip()

    provider = await detect_provider_for_domain(domain) or detect_provider(domain)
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

    # If we have portal creds we're driving the headless Okta capture in the
    # background — route the student through /auth/finalizing so they see a
    # "Setting up your account…" page (and the SMS-code prompt if MFA hits)
    # before landing on the dashboard.
    if portal_username and portal_password and portal_url:
        return RedirectResponse("/auth/finalizing")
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

    if portal_username and portal_password and portal_url:
        return RedirectResponse("/auth/finalizing")
    return RedirectResponse("/dashboard")


@router.get("/finalizing")
async def finalizing(request: Request):
    """
    Intermediate page shown after Microsoft/Google OAuth callback while the
    headless OpenClaw capture runs.  Polls /api/portal/finalize-status, surfaces
    the SMS MFA prompt inline, and redirects to /dashboard once cookies are
    captured.
    """
    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    # Lazy imports — avoid hard dependency on starlette templates from elsewhere
    from fastapi.templating import Jinja2Templates
    templates = Jinja2Templates(directory="app/templates")
    return templates.TemplateResponse(
        "finalizing.html",
        {"request": request, "student_email": email},
    )


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")
