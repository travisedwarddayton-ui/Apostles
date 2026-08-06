"""Public demo mode: open the app straight into real, already-ingested data.

Travis, 2026-08-06: apostles.realtimedata.ai is a demo, so it should not ask a
visitor to sign in. The data is already there; the demo just presents it.

Two things this deliberately does NOT do.

**It does not run the app without a student.** Every grounding path in Apostles
is anchored at a ``(:Student)`` root, and the sources a student may be grounded
in are capped by their institution's confession (see
``docs/engineering/confessional_isolation_architecture.md``). An anonymous
request would hand ``None`` down that path, and ``available_keys(None)`` is
fail-OPEN: a visitor would silently be answered out of every confession's canon
at once, which is the exact leakage the isolation architecture exists to make
impossible. So demo mode BINDS an already-ingested student to the session. From
the application's point of view nothing is different from a signed-in student:
same student anchor, same institution, same entitled graphs.

**It does not leave the write paths open.** Without a sign-in step every visitor
is anonymous-but-authorised, which turns anything that acts on an external
system into an open relay. The Populi crawlers would log in to a live seminary
portal with stored credentials; the Gmail actions would send mail; the deep
search would evict the resident model off the single 4090. Those routes answer
403 here. Reading, studying and chatting are untouched, and that is the whole of
what the demo needs to show.

The deny list is a prefix match on non-safe methods, and it is a DENY list on
purpose: a new read endpoint should work in the demo the day it is written,
while a new endpoint that reaches outside the box is a deliberate decision
someone has to come here and make.
"""

from __future__ import annotations

from starlette.responses import JSONResponse

from app.config import settings

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Paths whose non-safe methods are refused in demo mode, and why.
BLOCKED_PREFIXES: dict[str, str] = {
    # Live Populi crawls: these log in to a real seminary portal with the
    # credentials in .env and walk it. Never on an anonymous request.
    "/api/sync/": "course sync",
    "/api/portal/": "portal sign-in",
    "/api/lms/sync-modules": "module sync",
    "/api/lms/gaps/heal": "gap heal",
    "/api/lms/coverage/poll": "coverage crawl",
    "/api/lms/extract": "content extraction",
    "/api/lms/material/": "material transcription",
    "/api/lms/auto-schedule": "scheduling",
    "/api/lms/course/": "course material download",
    "/api/brightspace/": "Brightspace crawl",
    "/sync/": "sync jobs",
    # Outbound messaging on the student's behalf.
    "/api/email": "email actions",
    "/api/gmail": "Gmail actions",
    "/api/telegram/": "Telegram actions",
    "/api/calendar/": "calendar writes",
    # Identity: the demo student is fixed, and OAuth would rebind the session.
    "/api/profile": "profile edits",
    "/auth/": "sign-in flows",
}


def demo_block_reason(method: str, path: str) -> str | None:
    """Return why this request is refused in demo mode, or None to allow it."""
    if method.upper() in SAFE_METHODS:
        return None
    for prefix, reason in BLOCKED_PREFIXES.items():
        if path.startswith(prefix):
            return reason
    return None


class DemoModeMiddleware:
    """Bind the demo student to every session; refuse the outward-facing writes.

    Registered INSIDE SessionMiddleware (added before it in ``main.py``, since
    Starlette runs the last-added middleware outermost), so ``scope["session"]``
    is already populated here and mutating it is exactly what
    ``request.session[...] = ...`` does — SessionMiddleware re-serialises the
    same dict into the cookie on the way out.

    Deliberately a plain ASGI middleware rather than ``BaseHTTPMiddleware``:
    several endpoints return ``text/event-stream`` (``api/channel.py``,
    ``api/emails.py``), and BaseHTTPMiddleware sits in the response path where
    it can buffer or stall a stream. This one only inspects the scope.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not settings.demo_mode:
            await self.app(scope, receive, send)
            return

        reason = demo_block_reason(scope.get("method", "GET"), scope.get("path", ""))
        if reason:
            response = JSONResponse(
                status_code=403,
                content={
                    "error": "demo_read_only",
                    "detail": (
                        f"This demo is read-only, so {reason} is switched off. "
                        "The data you are looking at is already ingested."
                    ),
                },
            )
            await response(scope, receive, send)
            return

        session = scope.get("session")
        email = settings.demo_student_email
        if session is not None and email and not session.get("student_email"):
            session["student_email"] = email
            if "@" in email:
                session["university_domain"] = email.split("@", 1)[1]

        await self.app(scope, receive, send)
