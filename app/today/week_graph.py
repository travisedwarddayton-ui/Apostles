"""WeekBrief LangGraph — composes one student's view of the current week.

Mirrors the TodayBrief pattern (load_context → score → compose) but at
week granularity. Keyed by (student_email, iso_week) so re-running
inside the same week produces the same brief.

Replaces the hardcoded mockup calendar grid that the week thread was
rendering. The grid data now reads from real :LMSCalendarEvent +
:LMSAssignment nodes, scoped to the Mon–Sun window of the current
ISO week.

Scope:
  • A "week" is Monday 00:00 UTC → Sunday 23:59 UTC of the student's
    today. ISO-8601 weeks; matches what /api/threads renders.
  • The graph emits both a grid representation (one row per event with
    day-of-week + hour) and a top-level summary (which course's next
    assessment lands this week, etc.).
  • Per-student-graph scoped — every query reads only this student's
    FalkorDB graph. No fan-out at 10k scale.

Idempotency:
  • thread_id = `week-{email}-{YYYY-Wxx}` so two opens within the same
    ISO week hit the same Mongo checkpoint.
  • Composition is deterministic — no Qwen on the brief path.
  • Read-only against the graph.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.today.today_graph import _current_term_prefixes

logger = logging.getLogger(__name__)


class WeekState(TypedDict, total=False):
    student_email: str
    today_iso: str
    week_start_iso: str
    week_end_iso: str
    active_term_prefixes: list[str]
    events: list[dict]
    assessments: list[dict]
    summary: str
    brief: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _iso_week_bounds(today: date) -> tuple[str, str]:
    """Monday → Sunday of `today`'s ISO week, as ISO date strings."""
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def _iso_week_id(today: date) -> str:
    """`2026-W22` style identifier — stable Mongo thread key."""
    yr, wk, _ = today.isocalendar()
    return f"{yr}-W{wk:02d}"


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_context(state: WeekState) -> dict:
    today_iso = state.get("today_iso") or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(today_iso).date()
    start, end = _iso_week_bounds(today_dt)
    return {
        "today_iso": today_iso,
        "week_start_iso": start,
        "week_end_iso": end,
        "active_term_prefixes": _current_term_prefixes(today_dt),
        "trace": _trace("load_context", f"week {start} → {end}"),
    }


async def load_week_events(state: WeekState) -> dict:
    """Class meetings + LMS calendar events in the Mon-Sun window."""
    email = state["student_email"]
    start = state["week_start_iso"]
    end_excl = (
        datetime.fromisoformat(state["week_end_iso"]).date() + timedelta(days=1)
    ).isoformat()
    graph = get_student_graph(email)

    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start >= $start AND e.start < $end
            RETURN e.start, e.end, e.title, e.location, c.code, c.title
            ORDER BY e.start ASC
            """,
            {"start": start, "end": end_excl},
        )
        for row in res.result_set:
            s, en, title, loc, code, ctitle = row
            s_str = str(s) or ""
            try:
                t = datetime.fromisoformat(s_str.replace("Z", "+00:00"))
                day_of_week = t.weekday()         # 0=Mon
                hour = t.hour + t.minute / 60.0
            except Exception:
                day_of_week, hour = 0, 9.0
            # Duration: default 75 min for class events when end missing.
            try:
                te = datetime.fromisoformat(str(en).replace("Z", "+00:00"))
                dur_h = max(0.25, (te - t).total_seconds() / 3600.0)
            except Exception:
                dur_h = 1.25
            rows.append({
                "day": day_of_week,
                "start_h": round(hour, 2),
                "end_h": round(hour + dur_h, 2),
                "label": (code or ctitle or "").strip(),
                "sub": (loc or title or "").strip(),
                "kind": "cls",
            })
    except Exception as e:
        logger.debug("week events lookup failed: %s", e)
    return {"events": rows, "trace": _trace("load_week_events", f"{len(rows)} events")}


async def load_week_assessments(state: WeekState) -> dict:
    """Assignment due dates that land in the week — call them out as
    exam/submit blocks so the week view colours them differently."""
    email = state["student_email"]
    start = state["week_start_iso"]
    end_excl = (
        datetime.fromisoformat(state["week_end_iso"]).date() + timedelta(days=1)
    ).isoformat()
    graph = get_student_graph(email)

    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date >= $start AND a.due_date < $end
            RETURN a.title, c.code, a.due_date
            ORDER BY a.due_date ASC
            """,
            {"start": start, "end": end_excl},
        )
        for row in res.result_set:
            atitle, code, due = row
            d_str = str(due) or ""
            try:
                t = datetime.fromisoformat(d_str.replace("Z", "+00:00"))
                day = t.weekday()
                hour = t.hour + t.minute / 60.0
            except Exception:
                day, hour = 0, 23.5
            rows.append({
                "day": day,
                "start_h": round(hour - 0.5, 2),
                "end_h": round(hour, 2),
                "label": f"due · {(code or '').lower()}",
                "sub": atitle,
                "kind": "submit",
            })
    except Exception as e:
        logger.debug("week assessment lookup failed: %s", e)
    return {"assessments": rows, "trace": _trace("load_week_assessments", f"{len(rows)} due")}


async def compose_week(state: WeekState) -> dict:
    """Build the week brief + the merged event grid."""
    events = (state.get("events") or []) + (state.get("assessments") or [])
    events.sort(key=lambda r: (r["day"], r["start_h"]))

    start = state["week_start_iso"]
    end = state["week_end_iso"]
    n_events = len(events)
    n_assess = len(state.get("assessments") or [])

    if n_events == 0:
        summary = (
            f"Nothing on the calendar for the week of {start}. Either "
            f"the LMS hasn't published this week's events yet, or you're "
            f"between terms. Use the open time to drill weak concepts — "
            f"the today view shows which one is highest yield."
        )
    elif n_assess > 0:
        # Pick the closest assessment for the headline framing.
        first = sorted(state["assessments"], key=lambda r: (r["day"], r["start_h"]))[0]
        DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        summary = (
            f"This week is shaped by <em>{first['sub']}</em> ({DAYS[first['day']]}). "
            f"There are <b>{n_assess}</b> assessment(s) and "
            f"<b>{n_events - n_assess}</b> class meeting(s) in the window."
        )
    else:
        summary = (
            f"<b>{n_events}</b> class meeting(s) this week, no due dates. "
            f"Light work — use it to get ahead on the headline concept."
        )

    return {
        "brief": {
            "today_iso": state["today_iso"],
            "week_start_iso": start,
            "week_end_iso": end,
            "iso_week": _iso_week_id(datetime.fromisoformat(state["today_iso"]).date()),
            "active_term_prefixes": state.get("active_term_prefixes") or [],
            "summary": summary,
            "events": events,
            "counts": {
                "total": n_events,
                "classes": n_events - n_assess,
                "assessments": n_assess,
            },
        },
        "trace": _trace("compose_week", f"summary chars={len(summary)}"),
    }


# ─── Graph + runner ────────────────────────────────────────────────────────


def build_week_graph(checkpointer=None):
    g = StateGraph(WeekState)
    g.add_node("load_context",          load_context)
    g.add_node("load_week_events",      load_week_events)
    g.add_node("load_week_assessments", load_week_assessments)
    g.add_node("compose_week",          compose_week)
    g.add_edge(START, "load_context")
    g.add_edge("load_context",          "load_week_events")
    g.add_edge("load_week_events",      "load_week_assessments")
    g.add_edge("load_week_assessments", "compose_week")
    g.add_edge("compose_week",          END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_week_graph(student_email: str, today_iso: str | None = None) -> dict:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    iso = today_iso or datetime.now(timezone.utc).date().isoformat()
    week_id = _iso_week_id(datetime.fromisoformat(iso).date())
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_week_graph(cp)
        config = {
            "configurable": {"thread_id": f"week-{student_email}-{week_id}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "today_iso": iso,
            "trace": [],
        }, config=config)
    return out.get("brief") or {
        "today_iso": iso, "summary": "Week brief unavailable.",
        "events": [], "counts": {"total": 0, "classes": 0, "assessments": 0},
    }
