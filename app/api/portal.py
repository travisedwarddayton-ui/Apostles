'''Portal login — coordinates headless browser login + session capture.'''

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.auth.detect import detect_provider
from app.store import detect_provider_for_domain
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


class PortalLoginRequest(BaseModel):
    university_domain: str
    portal_url: str
    username: str
    password: str

class PortalConfirmRequest(BaseModel):
    university_domain: str
    student_email: str

class PortalSmsCodeRequest(BaseModel):
    student_email: str
    university_domain: str
    code: str


@router.post("/portal/login")
async def portal_login(request: Request, body: PortalLoginRequest):
    """Log into a university portal via headless browser, capture cookies."""
    # If the domain uses Google or Microsoft OAuth, redirect instead.
    # Save the portal credentials in the session so _post_login can use them
    # after OAuth to automatically authenticate the headless browser to Brightspace.
    provider = await detect_provider_for_domain(body.university_domain) or detect_provider(body.university_domain)
    if provider in ("google", "microsoft"):
        request.session["portal_username"] = body.username
        request.session["portal_password"] = body.password
        request.session["portal_university_domain"] = body.university_domain
        request.session["portal_url"] = body.portal_url
        return {
            "success": False,
            "redirect_to_oauth": True,
            "oauth_url": f"/auth/login/{body.university_domain}",
            "provider": provider,
            "message": f"This university uses {provider.title()} — sign in with your {body.university_domain} account.",
        }

    # Tell agent service to do the browser login.
    # Timeout must exceed the agents-side LoginGraph push_wait budget (90s)
    # plus navigation + classify overhead — otherwise FastAPI 504s before
    # the graph returns mfa_pending. See agents/src/login-graph/state.ts
    # `BUDGETS.MFA_PUSH_WAIT_MS`.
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

    # MFA required — pass the pending state through to the frontend
    if login_result.get("mfa_pending"):
        return {
            "success": False,
            "mfa_pending": True,
            "status": "mfa_pending",
            "university_domain": body.university_domain,
            "student_email": login_result.get("student_email", f"{body.username}@{body.university_domain}"),
            "message": login_result.get("message", "MFA verification required. Complete the prompt in your browser."),
        }

    if not login_result.get("success"):
        raise HTTPException(
            401,
            login_result.get("error", "Could not log into the portal. Check your credentials."),
        )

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

    return {
        "success": True,
        "student_email": student_email,
        "student_name": body.username,
        "university_domain": body.university_domain,
        "portals_captured": login_result.get("portals_captured", 0),
        "session_ttl_minutes": login_result.get("ttl_minutes", 480),
    }


@router.post("/portal/confirm")
async def portal_confirm(request: Request, body: PortalConfirmRequest):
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
        raise HTTPException(503, "Agent service unavailable.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Confirmation timed out.")

    if resp.status_code != 200:
        detail = "Confirmation failed."
        try:
            data = resp.json()
            detail = data.get("error", detail)
        except Exception:
            pass
        raise HTTPException(resp.status_code, detail)

    confirm_result = resp.json()

    # MFA still not done — pass back to frontend to keep waiting
    if confirm_result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": confirm_result.get("message", "MFA not yet completed. Please approve the request in your browser."),
        }

    if not confirm_result.get("success"):
        raise HTTPException(
            401,
            confirm_result.get("error", "Could not complete portal login."),
        )

    # Set session
    request.session["student_email"] = body.student_email
    request.session["university_domain"] = body.university_domain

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

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": confirm_result.get("portals_captured", 0),
    }


@router.get("/portal/finalize-status")
async def portal_finalize_status(student_email: str):
    """
    Polled by /auth/finalizing every 1.5s after OAuth callback. Combines
    Student.capture_started_at, .capture_ready_at, .capture_failed_at, .mfa_pending,
    and the existence of an active :PortalSession into a single state field the
    page can branch on.
    """
    graph = get_student_graph(student_email)
    result = graph.query(
        """
        MATCH (st:Student {email: $email})
        OPTIONAL MATCH (ps:PortalSession {student_email: $email})
          WHERE ps.status = 'active'
        RETURN st.mfa_pending AS mfa_pending,
               st.mfa_type AS mfa_type,
               st.mfa_university_domain AS mfa_domain,
               st.mfa_message AS mfa_message,
               st.capture_started_at AS started_at,
               st.capture_ready_at AS ready_at,
               st.capture_failed_at AS failed_at,
               st.capture_failure_reason AS failure_reason,
               count(ps) AS active_sessions
        """,
        {"email": student_email}
    )
    rec = first_dict(result)

    if not rec:
        return {"state": "pending"}

    # 1. Active MFA prompt always wins.
    if rec[0]:  # mfa_pending
        return {
            "state": "mfa_required",
            "mfa_type": rec[1],  # mfa_type
            "university_domain": rec[2],  # mfa_domain
            "message": rec[3],  # mfa_message
        }

    started_at = rec[4]  # started_at
    ready_at = rec[5]  # ready_at
    failed_at = rec[6]  # failed_at
    active_sessions = rec[7] or 0  # active_sessions

    # 2. A capture is in flight (started AND no terminal stamp yet) → wait.
    if started_at and not ready_at and not failed_at:
        return {"state": "pending"}

    # 3. The most-recent capture finished cleanly, OR no capture is in flight
    #    and the student has a pre-existing active PortalSession.
    if ready_at or (not started_at and active_sessions > 0):
        return {"state": "ready"}

    # 4. Most-recent capture failed.
    if failed_at:
        return {
            "state": "failed",
            "reason": rec[8] or "Sign-in could not be completed.",  # failure_reason
        }

    return {"state": "pending"}


@router.get("/portal/mfa-status")
async def portal_mfa_status(student_email: str):
    """
    Returns the student's pending MFA state (set by _capture_portal_session
    when /session/login returns mfa_pending).  Dashboard polls this on load
    and decides whether to render the SMS-code modal.
    """
    graph = get_student_graph(student_email)
    result = graph.query(
        """
        MATCH (st:Student {email: $email})
        RETURN st.mfa_pending AS pending, st.mfa_type AS type,
               st.mfa_university_domain AS domain, st.mfa_message AS message,
               st.mfa_pending_at AS pending_at
        """,
        {"email": student_email}
    )
    rec = first_dict(result)

    if not rec or not rec[0]:  # pending
        return {"mfa_pending": False}

    return {
        "mfa_pending": True,
        "mfa_type": rec[1],  # type
        "university_domain": rec[2],  # domain
        "message": rec[3],  # message
        "pending_at": rec[4],  # pending_at
    }


@router.post("/portal/sms-code")
async def portal_sms_code(request: Request, body: PortalSmsCodeRequest):
    """
    Forward an SMS MFA code from the dashboard to the agent service so it can
    fill the code into the headless browser and complete portal capture.
    """
    try:
        # 200s — submitOktaSmsCode + captureAndPersistPortals across 4 UT
        # portals can legitimately take 90+ seconds end-to-end.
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
        raise HTTPException(503, "Agent service unavailable.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "MFA submission timed out.")

    if resp.status_code >= 500:
        raise HTTPException(resp.status_code, "Agent service error completing MFA.")

    result = resp.json()

    if result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": result.get("message", "Code was not accepted. Please try again."),
        }

    if not result.get("success"):
        raise HTTPException(
            resp.status_code if resp.status_code != 200 else 400,
            result.get("error", "Could not complete SMS MFA."),
        )

    # Capture succeeded — clear the pending flag and mark capture ready.
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(body.student_email)
    result = graph.query(
        """
        MATCH (st:Student {email: $email})
        REMOVE st.mfa_pending, st.mfa_type, st.mfa_university_domain,
               st.mfa_message, st.mfa_pending_at
        SET st.last_login = $now, st.updated_at = $now,
            st.capture_ready_at = $now
        """,
        {
            "email": body.student_email,
            "now": now,
        }
    )

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": result.get("portals_captured", 0),
        "ttl_minutes": result.get("ttl_minutes", 480),
    }
