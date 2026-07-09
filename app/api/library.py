"""Library API — connect / sync / disconnect the student's Logos account.

Fail-closed and honest: until a Logos connect backend is wired (see the
architecture decision + app/library/backends.py), /connect/start returns a
clear message rather than faking a session. /sync runs the real LangGraph;
/disconnect really removes the connection + projected resources.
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


@router.post("/connect/start")
async def connect_start(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False, "message": "Please sign in first."}, status_code=401)
    try:
        from app.library.backends import begin_connect
    except Exception:
        return JSONResponse({
            "ok": False,
            "message": ("Logos connect isn't wired to a backend yet. Once the "
                        "connect method is chosen (OAuth vs. session), this will "
                        "open the Logos sign-in."),
        })
    auth_url = await begin_connect(email, request)
    return JSONResponse({"ok": True, "auth_url": auth_url})


@router.get("/callback")
async def connect_callback(request: Request):
    """OAuth/redirect return — hand off to the backend to complete + store the
    verified connection, then bounce back to /library."""
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False, "message": "Please sign in first."}, status_code=401)
    try:
        from app.library.backends import complete_connect
    except Exception:
        return JSONResponse({"ok": False, "message": "Logos backend not configured."})
    await complete_connect(email, request)
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/library")


@router.post("/sync")
async def sync(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False, "message": "Please sign in first."}, status_code=401)
    if not await logos.get_connection(email):
        return JSONResponse({"ok": False, "message": "Connect your Logos account first."})
    from app.sync.logos_library_graph import run_logos_sync
    result = await run_logos_sync(email)
    if result.get("reason") in {"backend_not_configured", "not_connected"}:
        return JSONResponse({"ok": False,
                             "message": "Logos library backend isn't configured yet."})
    return JSONResponse({"ok": True, "synced": result.get("synced", 0),
                         "projected": result.get("projected", 0)})


@router.post("/disconnect")
async def disconnect(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"ok": False}, status_code=401)
    await logos.disconnect(email)
    return JSONResponse({"ok": True})
