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

@router.post("/portal/login")
async def portal_login(request: Request, body: PortalLoginRequest):
    """Log into a university portal via headless browser, capture cookies."""
    # If the domain uses Google or Microsoft OAuth, redirect instead.
    # Save the portal credentials in the session so _post_login can use them
    # after OAuth to automatically authenticate the headless browser to Brightspace.
    provider = await detect_provider_for_domain(body.university_domain) or detect_provider(body.university_domain)
    if provider in ("google", "microsoft"):
        # OAuth-backed universities: redirect to provider, no headless capture.
        # We do NOT stash username/password here — the student types their real
        # NetID + password + Duo at the IdP page (MS Entra for NYU). The
        # post-auth LangGraph (app/sync/post_auth_graph.py) handles all data
        # fetching afterwards via OAuth tokens, eliminating the redundant
        # headless brightspace login that previously triggered a second Duo.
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




