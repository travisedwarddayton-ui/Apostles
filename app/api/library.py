"""Library API — connect Logos, browse the owned-book catalog, approve books.

Flow: connect (headless login → fetch catalog) → the student is shown the
catalog and APPROVES specific books → only approved books enter their library.
No bulk scrape. Credentials pass straight through to the agents-service login
and are never stored.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.library import logos

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/library", tags=["library"])


def _email(request: Request) -> str | None:
    return request.session.get("student_email")


@router.post("/connect")
async def connect(request: Request):
    """Log into Logos with the student's credentials and load their catalog
    (available for approval). Body: {logos_email, logos_password}."""
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False, "message": "Please sign in first."}, status_code=401)
    body = await request.json()
    logos_email = (body.get("logos_email") or "").strip()
    logos_password = body.get("logos_password") or ""
    if not logos_email or not logos_password:
        return JSONResponse({"ok": False, "message": "Enter your Logos email and password."})
    from app.library.backends import connect_with_credentials
    return JSONResponse(await connect_with_credentials(email, logos_email, logos_password))


@router.get("/available")
async def available(request: Request):
    """Books in the connected account not yet approved into the library."""
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False}, status_code=401)
    from app.library.backends import list_available
    return JSONResponse({"ok": True, "resources": await list_available(email)})


@router.post("/approve")
async def approve(request: Request):
    """Add the student-approved books to their library. Body: {resource_ids:[...]}."""
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False}, status_code=401)
    if not await logos.get_connection(email):
        return JSONResponse({"ok": False, "message": "Connect your Logos account first."})
    body = await request.json()
    ids = body.get("resource_ids") or []
    if not isinstance(ids, list) or not ids:
        return JSONResponse({"ok": False, "message": "Select at least one book to add."})
    from app.library.backends import approve_resources
    return JSONResponse(await approve_resources(email, [str(i) for i in ids]))


@router.post("/sync")
async def sync(request: Request):
    """Re-fetch the Logos catalog (for newly-purchased books) using the stored
    session — no re-login. New books appear under 'available' for approval."""
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False}, status_code=401)
    from app.library.backends import resync
    return JSONResponse(await resync(email))


@router.post("/disconnect")
async def disconnect(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False}, status_code=401)
    await logos.disconnect(email)
    return JSONResponse({"ok": True})
