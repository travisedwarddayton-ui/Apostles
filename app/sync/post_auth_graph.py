"""
PostAuthSync — LangGraph that runs after a student completes OAuth.

Replaces the headless-Brightspace-capture path. Triggered from
/auth/callback/google (the second leg of the chained MS → Google OAuth);
fans out in parallel to fetch profile + calendar + email + LMS data from
the relevant APIs using the OAuth tokens stored on the student doc.

State, nodes, and edges follow the design submitted in chat
(see "LangGraph design: PostAuthSync"). Each fetcher node is **tolerant
of a missing token** — returns a "skipped" trace entry instead of
failing the whole graph, so partial sync works (e.g. a student who
declines Google scopes still gets MS profile + briefing over whatever
data we did capture).

Brightspace nodes are explicit NOT_IMPLEMENTED placeholders (fail-closed
per project rules) until NYU IT confirms which D2L auth path we can
register against.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, TypedDict

import httpx
from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.mongo_driver import get_mongo_client
from app.neo4j_driver import get_student_graph, initialize_student_graph
from app.store import get_oauth_tokens

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────────


class Credentials(TypedDict, total=False):
    ms: dict[str, Any] | None        # {access_token, refresh_token, expires_at}
    google: dict[str, Any] | None
    brightspace: dict[str, Any] | None


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class ErrorEntry(TypedDict):
    node: str
    source: str
    code: str
    message: str


class Outcome(TypedDict, total=False):
    kind: Literal["ok", "partial", "failed"]
    completed_at: str
    summary: dict[str, int]


class State(TypedDict, total=False):
    # Input
    student_email: str
    university_domain: str
    invocation_id: str
    # Loaded
    credentials: Credentials
    # Outputs (each fetcher writes one)
    calendar_events: list[dict[str, Any]]
    emails: list[dict[str, Any]]
    courses: list[dict[str, Any]]
    assignments: list[dict[str, Any]]
    files: list[dict[str, Any]]
    briefing: dict[str, Any] | None
    # Observability — append reducers
    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[ErrorEntry], operator.add]
    # Terminal
    outcome: Outcome


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


def _err(node: str, source: str, code: str, message: str) -> list[ErrorEntry]:
    return [{"node": node, "source": source, "code": code, "message": message}]


# ─────────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────────


async def load_credentials(state: State) -> dict[str, Any]:
    """Read both MS and Google token bags off the Student doc."""
    email = state["student_email"]
    ms = await get_oauth_tokens(email, "microsoft")
    google = await get_oauth_tokens(email, "google")
    creds: Credentials = {"ms": ms, "google": google, "brightspace": None}

    have = [k for k, v in creds.items() if v]
    if not have:
        return {
            "credentials": creds,
            "outcome": {
                "kind": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "summary": {},
            },
            "errors": _err(
                "load_credentials", "store", "NO_TOKENS",
                f"No OAuth tokens found for {email}; cannot sync.",
            ),
            "trace": _trace("load_credentials", "no tokens"),
        }
    return {
        "credentials": creds,
        "trace": _trace("load_credentials", f"have: {', '.join(have)}"),
    }


async def fetch_profile(state: State) -> dict[str, Any]:
    """MS Graph /me. Persists name + avatar to (:Student)."""
    ms = (state.get("credentials") or {}).get("ms")
    if not ms:
        return {"trace": _trace("fetch_profile", "skipped (no MS token)")}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(
                "https://graph.microsoft.com/v1.0/me",
                headers={"Authorization": f"Bearer {ms['access_token']}"},
            )
            r.raise_for_status()
            profile = r.json()
        # Persist to Falkor
        graph = get_student_graph(state["student_email"])
        graph.query(
            "MERGE (st:Student {email: $email}) "
            "SET st.name = $name, st.job_title = $title, "
            "    st.profile_updated_at = $now",
            {
                "email": state["student_email"],
                "name": profile.get("displayName"),
                "title": profile.get("jobTitle"),
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {"trace": _trace("fetch_profile", f"name={profile.get('displayName')}")}
    except httpx.HTTPStatusError as e:
        return {
            "errors": _err("fetch_profile", "ms_graph", "HTTP_ERROR", str(e)),
            "trace": _trace("fetch_profile", f"http error: {e.response.status_code}"),
        }
    except Exception as e:
        return {
            "errors": _err("fetch_profile", "ms_graph", "UNEXPECTED", str(e)),
            "trace": _trace("fetch_profile", f"crash: {e}"),
        }


async def fetch_calendar(state: State) -> dict[str, Any]:
    """Google Calendar /events for next 6 months. MERGE into (:CalendarEvent)."""
    google = (state.get("credentials") or {}).get("google")
    if not google:
        return {"trace": _trace("fetch_calendar", "skipped (no Google token)")}
    try:
        from app.sync.calendar_sync import fetch_google_calendar
        result = await fetch_google_calendar(google["access_token"])
        events = result.get("events") or []
        graph = get_student_graph(state["student_email"])
        for ev in events:
            graph.query(
                "MERGE (st:Student {email: $email}) "
                "MERGE (ev:CalendarEvent {gcal_id: $gcal_id}) "
                "MERGE (st)-[:HAS_EVENT]->(ev) "
                "SET ev.summary = $summary, ev.start = $start, ev.end = $end, "
                "    ev.location = $location, ev.updated_at = $now",
                {
                    "email": state["student_email"],
                    "gcal_id": ev.get("id"),
                    "summary": ev.get("summary"),
                    "start": (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date"),
                    "end": (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date"),
                    "location": ev.get("location"),
                    "now": datetime.now(timezone.utc).isoformat(),
                },
            )
        return {
            "calendar_events": events,
            "trace": _trace("fetch_calendar", f"persisted {len(events)} events"),
        }
    except Exception as e:
        return {
            "errors": _err("fetch_calendar", "google_calendar", "FETCH_FAILED", str(e)),
            "trace": _trace("fetch_calendar", f"failed: {e}"),
        }


async def fetch_email(state: State) -> dict[str, Any]:
    """Gmail messages metadata, 6mo window. MERGE into (:EmailThread)."""
    google = (state.get("credentials") or {}).get("google")
    if not google:
        return {"trace": _trace("fetch_email", "skipped (no Google token)")}
    try:
        from app.sync.email_sync import fetch_google_emails
        result = await fetch_google_emails(google["access_token"])
        messages = result.get("messages") or []
        graph = get_student_graph(state["student_email"])
        for msg in messages:
            headers = {h["name"].lower(): h["value"] for h in (msg.get("payload") or {}).get("headers", [])}
            graph.query(
                "MERGE (st:Student {email: $email}) "
                "MERGE (em:EmailThread {gmail_id: $gmail_id}) "
                "MERGE (st)-[:HAS_EMAIL]->(em) "
                "SET em.subject = $subject, em.sender = $sender, em.received_at = $date, "
                "    em.snippet = $snippet, em.updated_at = $now",
                {
                    "email": state["student_email"],
                    "gmail_id": msg.get("id"),
                    "subject": headers.get("subject"),
                    "sender": headers.get("from"),
                    "date": headers.get("date"),
                    "snippet": msg.get("snippet"),
                    "now": datetime.now(timezone.utc).isoformat(),
                },
            )
        return {
            "emails": messages,
            "trace": _trace("fetch_email", f"persisted {len(messages)} emails"),
        }
    except Exception as e:
        return {
            "errors": _err("fetch_email", "gmail", "FETCH_FAILED", str(e)),
            "trace": _trace("fetch_email", f"failed: {e}"),
        }


async def fetch_courses(state: State) -> dict[str, Any]:
    """Brightspace /enrollments/myenrollments. NOT IMPLEMENTED (fail-closed)."""
    return {
        "courses": [],
        "errors": _err(
            "fetch_courses", "brightspace", "NOT_IMPLEMENTED",
            "Brightspace auth path is pending NYU IT confirmation "
            "(D2L OAuth2 / API key / app-id route).",
        ),
        "trace": _trace("fetch_courses", "skipped — Brightspace auth not provisioned"),
    }


async def fetch_assignments(state: State) -> dict[str, Any]:
    if not state.get("courses"):
        return {"assignments": [], "trace": _trace("fetch_assignments", "skipped (no courses)")}
    return {
        "assignments": [],
        "errors": _err(
            "fetch_assignments", "brightspace", "NOT_IMPLEMENTED",
            "Depends on fetch_courses; waiting on NYU IT.",
        ),
        "trace": _trace("fetch_assignments", "skipped — Brightspace not provisioned"),
    }


async def fetch_files(state: State) -> dict[str, Any]:
    if not state.get("courses"):
        return {"files": [], "trace": _trace("fetch_files", "skipped (no courses)")}
    return {
        "files": [],
        "errors": _err(
            "fetch_files", "brightspace", "NOT_IMPLEMENTED",
            "Depends on fetch_courses; waiting on NYU IT.",
        ),
        "trace": _trace("fetch_files", "skipped — Brightspace not provisioned"),
    }


async def generate_briefing(state: State) -> dict[str, Any]:
    """Call the existing email_agent at the agents service. Lets the agent
    reason over whatever the fetchers produced (emails, calendar, courses)
    and write the briefing to (:Student).briefing.
    """
    emails = state.get("emails") or []
    if not emails:
        return {"trace": _trace("generate_briefing", "skipped (no emails)")}

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        "Generate the student's daily briefing now. Use "
                        "neo4j_query / neo4j_semantic_search to read the "
                        "CalendarEvent, EmailThread, and any LMSCourse nodes "
                        "anchored to this student. Tier into urgent / "
                        "important / normal and persist as Student.briefing."
                    ),
                    "student_email": state["student_email"],
                    "agent": "email_agent",
                    "conversation_id": f"briefing-{state['invocation_id']}",
                },
            )
            r.raise_for_status()
        return {"trace": _trace("generate_briefing", "agent invoked")}
    except Exception as e:
        return {
            "errors": _err("generate_briefing", "email_agent", "AGENT_FAILED", str(e)),
            "trace": _trace("generate_briefing", f"agent error: {e}"),
        }


async def persist_briefing(state: State) -> dict[str, Any]:
    """Terminal node — stamp sync_completed_at + outcome.kind based on errors."""
    errors = state.get("errors") or []
    only_brightspace = errors and all(e["source"] == "brightspace" for e in errors)
    kind: Literal["ok", "partial", "failed"]
    if not errors:
        kind = "ok"
    elif only_brightspace:
        kind = "partial"  # expected — waiting on NYU IT
    else:
        kind = "partial"

    summary = {
        "calendar_events": len(state.get("calendar_events") or []),
        "emails": len(state.get("emails") or []),
        "courses": len(state.get("courses") or []),
        "errors": len(errors),
    }
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(state["student_email"])
    graph.query(
        "MERGE (st:Student {email: $email}) "
        "SET st.sync_completed_at = $now, st.last_sync_outcome = $kind",
        {"email": state["student_email"], "now": now, "kind": kind},
    )
    return {
        "outcome": {"kind": kind, "completed_at": now, "summary": summary},
        "trace": _trace("persist_briefing", f"outcome={kind} {summary}"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Routers
# ─────────────────────────────────────────────────────────────────────────────


def after_load(state: State) -> list[str] | str:
    """Fan out in parallel after credentials are loaded. END early on failure."""
    if state.get("outcome", {}).get("kind") == "failed":
        return END
    return ["fetch_profile", "fetch_calendar", "fetch_email", "fetch_courses"]


def after_courses(state: State) -> list[str]:
    return ["fetch_assignments", "fetch_files"]


# ─────────────────────────────────────────────────────────────────────────────
# Build
# ─────────────────────────────────────────────────────────────────────────────


def build_post_auth_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("load_credentials", load_credentials)
    g.add_node("fetch_profile", fetch_profile)
    g.add_node("fetch_calendar", fetch_calendar)
    g.add_node("fetch_email", fetch_email)
    g.add_node("fetch_courses", fetch_courses)
    g.add_node("fetch_assignments", fetch_assignments)
    g.add_node("fetch_files", fetch_files)
    g.add_node("generate_briefing", generate_briefing)
    g.add_node("persist_briefing", persist_briefing)

    g.add_edge(START, "load_credentials")
    g.add_conditional_edges(
        "load_credentials",
        after_load,
        {
            "fetch_profile": "fetch_profile",
            "fetch_calendar": "fetch_calendar",
            "fetch_email": "fetch_email",
            "fetch_courses": "fetch_courses",
            END: END,
        },
    )

    # Profile, calendar, email all converge into generate_briefing.
    # fetch_courses fans into assignments + files which then converge too.
    g.add_edge("fetch_profile", "generate_briefing")
    g.add_edge("fetch_calendar", "generate_briefing")
    g.add_edge("fetch_email", "generate_briefing")
    g.add_conditional_edges(
        "fetch_courses",
        after_courses,
        {"fetch_assignments": "fetch_assignments", "fetch_files": "fetch_files"},
    )
    g.add_edge("fetch_assignments", "generate_briefing")
    g.add_edge("fetch_files", "generate_briefing")

    g.add_edge("generate_briefing", "persist_briefing")
    g.add_edge("persist_briefing", END)

    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


# ─────────────────────────────────────────────────────────────────────────────
# Driver / public API
# ─────────────────────────────────────────────────────────────────────────────


async def run_post_auth_sync(student_email: str) -> dict[str, Any]:
    """Run the graph synchronously (within whatever event loop calls it).

    Uses MongoDB as the checkpointer so a crash mid-graph can resume on
    next invocation with the same student_email.
    """
    initialize_student_graph(student_email)  # idempotent Falkor index init

    invocation_id = f"{int(time.time() * 1000)}"
    client = get_mongo_client()
    async with AsyncMongoDBSaver.from_conn_string(
        settings.mongo_uri,
        db_name="dio",
    ) as checkpointer:
        graph = build_post_auth_graph(checkpointer)
        config = {"configurable": {"thread_id": f"sync-{student_email}-{invocation_id}"}}
        final_state = await graph.ainvoke(
            {
                "student_email": student_email,
                "university_domain": student_email.split("@", 1)[-1],
                "invocation_id": invocation_id,
                "trace": [],
                "errors": [],
            },
            config=config,
        )

    logger.info(
        "[post-auth-sync] %s outcome=%s",
        student_email,
        (final_state or {}).get("outcome"),
    )
    return final_state


async def enqueue_post_auth_sync(student_email: str) -> None:
    """Entry-point called from /auth/callback/google as a BackgroundTask.

    We catch all exceptions here so a graph crash never propagates back into
    the request handler (which has already returned a RedirectResponse).
    """
    try:
        await run_post_auth_sync(student_email)
    except Exception as e:
        logger.exception("[post-auth-sync] crashed for %s: %s", student_email, e)
