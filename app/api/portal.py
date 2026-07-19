'''Portal login — coordinates headless browser login + session capture.'''

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.auth.detect import detect_provider
from app.store import detect_provider_for_domain
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props
from app.rate_limit import enforce_portal_login_limit, clear_portal_login_limit

logger = logging.getLogger(__name__)
router = APIRouter()


# Multi-tenant portal suffix. Kept server-side ONLY: the browser sends a bare
# school code and we build the full host here, so the vendor's domain never
# appears in any served HTML/JS or in client-visible network payloads.
_PORTAL_SUFFIX = "populiweb.com"


def _resolve_portal(body: "PortalLoginRequest") -> tuple[str, str]:
    """(university_domain, portal_url) resolved from the student's school code.

    The client posts only a bare code (or, for backward compat, may still send
    an explicit domain/url). Normalization to `<sub>.<suffix>` happens here so
    the suffix is never shipped to the browser."""
    if body.university_domain and body.portal_url:
        return body.university_domain, body.portal_url
    raw = (body.school_code or body.university_domain or "").strip().lower()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/", 1)[0]                      # strip any path
    sub = raw.split(".", 1)[0]                      # first label only
    sub = "".join(ch for ch in sub if ch.isalnum() or ch == "-")
    if not sub:
        raise HTTPException(422, "Enter your school portal address.")
    domain = f"{sub}.{_PORTAL_SUFFIX}"
    return domain, f"https://{domain}"


class PortalLoginRequest(BaseModel):
    username: str
    password: str
    school_code: str | None = None
    # Legacy/explicit fields — optional now that the server resolves the host.
    university_domain: str | None = None
    portal_url: str | None = None

class PortalConfirmRequest(BaseModel):
    university_domain: str
    student_email: str

class PortalSmsCodeRequest(BaseModel):
    student_email: str
    university_domain: str
    code: str

@router.post("/portal/login")
async def portal_login(request: Request, body: PortalLoginRequest, background_tasks: BackgroundTasks):
    """Log into a university portal via headless browser, capture cookies."""
    # Brute-force / probe guard: tight per-(IP, account) limit with a loose
    # per-IP backstop, so a campus NAT never locks a whole school out.
    # Counts this attempt; cleared below once credentials are accepted.
    _rl_ip = await enforce_portal_login_limit(request, body.username)
    # Resolve the school code → full portal host server-side, then work off the
    # resolved values (all downstream references read body.*).
    body.university_domain, body.portal_url = _resolve_portal(body)
    # If the domain uses Google or Microsoft OAuth, redirect instead.
    # Save the portal credentials in the session so _post_login can use them
    # after OAuth to automatically authenticate the headless browser to Brightspace.
    # Agentic-not-API. Every domain goes through the agents service /session/login,
    # which drives OpenClaw (the same browser the post-login agents will use) to
    # perform the real portal login with the student's NetID + password. OpenClaw
    # retains the resulting cookies; agents share that session for all subsequent
    # scraping (email, calendar, courses). No OAuth, no admin consent, no second
    # Duo prompt. See agents/src/login-graph/ + agents/src/server.ts.
    #
    # Timeout must exceed the agents-side LoginGraph push_wait budget (90s) plus
    # navigation + classify overhead — otherwise FastAPI 504s before the graph
    # returns mfa_pending. See agents/src/login-graph/state.ts BUDGETS.MFA_PUSH_WAIT_MS.
    try:
        async with httpx.AsyncClient(timeout=150.0) as client:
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
        raise HTTPException(503, "Service temporarily unavailable. Please try again.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Portal login timed out. The portal may be slow.")

    if resp.status_code != 200:
        # Log the upstream detail server-side; never echo it to the client (it
        # can carry portal-vendor error text / automation internals).
        try:
            logger.warning("[portal_login] upstream %s: %s",
                           resp.status_code, resp.json().get("error"))
        except Exception:
            logger.warning("[portal_login] upstream %s (unparseable body)", resp.status_code)
        try:
            from app.notify import notify_login_failure
            background_tasks.add_task(notify_login_failure, body.username,
                                      body.university_domain,
                                      f"upstream {resp.status_code}")
        except Exception:
            pass
        raise HTTPException(resp.status_code, "Could not sign in. Check your credentials and try again.")

    login_result = resp.json()

    # MFA required — credentials were accepted, so this IP is not abusing login.
    if login_result.get("mfa_pending"):
        await clear_portal_login_limit(_rl_ip)
        return {
            "success": False,
            "mfa_pending": True,
            "status": "mfa_pending",
            "university_domain": body.university_domain,
            "student_email": login_result.get("student_email", f"{body.username}@{body.university_domain}"),
            "message": login_result.get("message", "MFA verification required. Complete the prompt in your browser."),
        }

    if not login_result.get("success"):
        if login_result.get("error"):
            logger.warning("[portal_login] failure: %s", login_result["error"])
        try:
            from app.notify import notify_login_failure
            background_tasks.add_task(notify_login_failure, body.username,
                                      body.university_domain,
                                      str(login_result.get("error") or "credentials rejected"))
        except Exception:
            pass
        raise HTTPException(401, "Could not sign in. Check your credentials and try again.")

    # Successful credential check — reset this IP's attempt counter.
    await clear_portal_login_limit(_rl_ip)

    # Upsert student profile in Neo4j
    student_email = login_result.get("student_email", f"{body.username}@{body.university_domain}")
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query(
        """
        MERGE (st:Student {email: $email})
        SET st.university_domain = $domain,
                st.portal_url = $portal_url,
                st.name = COALESCE(st.name, $username),
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
        """,
        {
            "email": student_email,
            "domain": body.university_domain,
            "portal_url": body.portal_url,
            "username": body.username,
            "now": now,
        }
    )

    request.session["student_email"] = student_email
    request.session["university_domain"] = body.university_domain

    # Tenancy is decided by WHERE they logged in, never by parsing the
    # (often synthesized) student identifier. Mandatory composite key.
    try:
        from app.schema.tenant_keys import stamp_student_tenant
        await stamp_student_tenant(student_email, body.university_domain)
    except Exception as e:
        logger.warning(f"[portal_login] tenant stamp failed: {e}")

    # Spawn the agentic data-fetch graph in the background.
    # Each leaf invokes an agent (email/calendar/brightspace) which uses
    # session_load + browser_set_cookies + OpenClaw to scrape the portal.
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, student_email)
    except Exception as e:
        logger.warning(f"[portal_login] could not enqueue PostAuthSync for {student_email}: {e}")

    # first login from an unknown campus: harvest its logo/name from the
    # public portal page so the nav wears the school's own mark (fail-soft)
    try:
        from app.branding_config import harvest_institution_branding
        background_tasks.add_task(harvest_institution_branding, body.university_domain)
    except Exception:
        pass

    # tell the operator (fail-soft, never blocks the student)
    try:
        from app.notify import notify_login
        background_tasks.add_task(notify_login, student_email, body.university_domain)
    except Exception:
        pass

    # classmate-referral attribution (fail-soft; cookie set by /r/<code>)
    try:
        ref_code = request.cookies.get("apx_ref")
        if ref_code:
            from app.api.landing import record_referral_conversion
            background_tasks.add_task(record_referral_conversion, ref_code, student_email)
    except Exception:
        pass

    return {
        "success": True,
        "student_email": student_email,
        "student_name": body.username,
        "university_domain": body.university_domain,
        "portals_captured": login_result.get("portals_captured", 0),
        "session_ttl_minutes": login_result.get("ttl_minutes", 480),
    }


@router.post("/portal/confirm")
async def portal_confirm(request: Request, body: PortalConfirmRequest, background_tasks: BackgroundTasks):
    """Complete portal login after the student finishes MFA in the browser."""
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/confirm",
                json={
                    "university_domain": body.university_domain,
                    "student_email": body.student_email,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Service temporarily unavailable. Please try again.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Confirmation timed out.")

    if resp.status_code != 200:
        try:
            logger.warning("[portal_confirm] upstream %s: %s",
                           resp.status_code, resp.json().get("error"))
        except Exception:
            logger.warning("[portal_confirm] upstream %s (unparseable body)", resp.status_code)
        raise HTTPException(resp.status_code, "Could not complete sign-in. Please try again.")

    confirm_result = resp.json()

    # MFA still not done — pass back to frontend to keep waiting
    if confirm_result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": confirm_result.get("message", "MFA not yet completed. Please approve the request in your browser."),
        }

    if not confirm_result.get("success"):
        if confirm_result.get("error"):
            logger.warning("[portal_confirm] failure: %s", confirm_result["error"])
        raise HTTPException(401, "Could not complete sign-in. Please try again.")

    # Set session
    request.session["student_email"] = body.student_email
    request.session["university_domain"] = body.university_domain

    try:
        from app.schema.tenant_keys import stamp_student_tenant
        await stamp_student_tenant(body.student_email, body.university_domain)
    except Exception as e:
        logger.warning(f"[portal_login/mfa] tenant stamp failed: {e}")

    # Upsert student
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(body.student_email)
    result = graph.query(
        """
        MERGE (st:Student {email: $email})
        SET st.university_domain = $domain,
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
        """,
        {
            "email": body.student_email,
            "domain": body.university_domain,
            "now": now,
        }
    )

    # MFA-mediated success path: kick off PostAuthSync for this student now
    # that the captured cookies are in :PortalSession.
    try:
        from app.notify import notify_login
        background_tasks.add_task(notify_login, body.student_email,
                                  body.university_domain, via="portal+mfa")
    except Exception:
        pass
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, body.student_email)
    except Exception as e:
        logger.warning(f"[portal_confirm] could not enqueue PostAuthSync for {body.student_email}: {e}")

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": confirm_result.get("portals_captured", 0),
    }


@router.post("/portal/sms-code")
async def portal_sms_code(request: Request, body: PortalSmsCodeRequest, background_tasks: BackgroundTasks):
    """Forward an SMS MFA code from the dashboard to the agent service so it
    can fill the code into the live OpenClaw page and complete portal capture.

    NYU's "Duo" MFA is actually SMS-OTP: after the agent clicks the Duo
    factor tile, NYU sends a 7-digit code to the student's phone. The
    student types it here; the agent types it into the form and
    captureAndPersistPortals snapshots the resulting cookies into
    :PortalSession in Falkor.
    """
    try:
        # 200s — submitOktaSmsCode + captureAndPersistPortals across portals
        # can legitimately take 60-90s end-to-end.
        async with httpx.AsyncClient(timeout=200.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/sms-code",
                json={
                    "student_email": body.student_email,
                    "university_domain": body.university_domain,
                    "code": body.code,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Service temporarily unavailable. Please try again.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "MFA submission timed out.")

    if resp.status_code >= 500:
        raise HTTPException(resp.status_code, "Could not complete sign-in. Please try again.")

    result = resp.json()

    if result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": result.get("message", "Code was not accepted. Please try again."),
        }

    if not result.get("success"):
        if result.get("error"):
            logger.warning("[portal_sms_code] failure: %s", result["error"])
        raise HTTPException(
            resp.status_code if resp.status_code != 200 else 400,
            "That code was not accepted. Please try again.",
        )

    # Upsert (:Student) in this student's FalkorDB graph + set the FastAPI
    # session so /dashboard recognises them on the next request. Both are
    # critical — without the session, /dashboard 302s back to / and the
    # student sees the login wizard a second time ("the flow repeats").
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    try:
        graph = get_student_graph(body.student_email)
        graph.query(
            """
            MERGE (st:Student {email: $email})
            SET st.university_domain = $domain,
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
            """,
            {"email": body.student_email, "domain": body.university_domain, "now": now},
        )
    except Exception as e:
        logger.warning(f"[portal_sms_code] Student upsert failed for {body.student_email}: {e}")

    request.session["student_email"] = body.student_email
    request.session["university_domain"] = body.university_domain

    # Spawn PostAuthSync now that the portal session is captured.
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, body.student_email)
    except Exception as e:
        logger.warning(f"[portal_sms_code] could not enqueue PostAuthSync for {body.student_email}: {e}")

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": result.get("portals_captured", 0),
        "ttl_minutes": result.get("ttl_minutes", 480),
    }
