"""Initiative graph — Dio's opening move on any chat surface.

The platform has the student's whole graph and a learner model, so it
should never wait for the student to speak first. On opening a surface
(course / today / concept), this graph gathers that surface's real state,
decides — deterministically, in Python — the single highest-value way to
lead, and has Qwen compose Dio's first message + leading quick-replies.

Pipeline (each node = one trace step):

    gather -> decide -> compose

decide is the product logic and lives in code (a priority ladder), not in
a prompt. compose only renders the chosen move via the cached
opener-synthesis layer, so every opener is grounded and no two students
get the same canned line.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.initiative.opener_synthesis import synthesize_opener
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

_MASTERY_LABEL = {0: "unknown", 1: "exposed", 2: "developing", 3: "solid"}


class InitState(TypedDict, total=False):
    email: str
    surface: str            # 'course' | 'today' | 'concept'
    scope_id: str           # lms_id / concept_key (empty for today)
    scope_title: str
    signals: dict
    move: str
    move_focus: str
    message: str
    quick_replies: list[str]
    trace: list[str]


def _iso_now() -> datetime:
    return datetime.now(timezone.utc)


def _days_until(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - _iso_now()).total_seconds() / 86400.0
    except (ValueError, TypeError):
        return None


def _load_learner(g, email: str, course_lms_id: str) -> dict:
    try:
        rows = g.query(
            "MATCH (m:CourseLearnerModel {student_email:$e, course_lms_id:$c}) "
            "RETURN m.model_json LIMIT 1", {"e": email, "c": course_lms_id}
        ).result_set or []
        if rows and rows[0][0]:
            return json.loads(rows[0][0])
    except Exception as e:
        logger.debug("learner load failed: %s", e)
    return {}


def _next_deadlines(g, course_lms_id: str | None, *, horizon_days: float = 5.0,
                    limit: int = 3) -> list[dict]:
    """Upcoming assignments (within horizon), soonest first."""
    if course_lms_id:
        cy = ("MATCH (c:LMSCourse {lms_id:$cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
              "RETURN a.title AS t, coalesce(a.due_at,a.due_date) AS due, c.title AS course")
        params = {"cid": course_lms_id}
    else:
        cy = ("MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
              "RETURN a.title AS t, coalesce(a.due_at,a.due_date) AS due, c.title AS course")
        params = {}
    out = []
    try:
        for t, due, course in (g.query(cy, params).result_set or []):
            d = _days_until(due)
            if d is not None and 0 <= d <= horizon_days:
                out.append({"title": t, "due": due, "days": round(d, 1),
                            "course": course})
    except Exception as e:
        logger.debug("deadline pull failed: %s", e)
    out.sort(key=lambda x: x["days"])
    return out[:limit]


def _central_concepts(g, course_lms_id: str, limit: int = 5) -> list[str]:
    """Concept names, most-central first.  Returns NAMES only — never the raw
    mention_count, so Qwen can't mistake a weight for a grade/points."""
    try:
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:COVERS]->(k:LMSConcept) "
            "RETURN k.name AS n, coalesce(k.mention_count,1) AS mc "
            "ORDER BY mc DESC LIMIT $lim",
            {"cid": course_lms_id, "lim": limit}).result_set or []
        return [n for n, _mc in rows if n]
    except Exception as e:
        logger.debug("central concepts failed: %s", e)
        return []


# ---------------------------------------------------------------------------
# gather
# ---------------------------------------------------------------------------
async def gather_node(state: InitState) -> dict:
    email = state["email"]
    surface = state["surface"]
    g = get_student_graph(email)
    sig: dict[str, Any] = {"course_title": state.get("scope_title", "")}

    if surface == "course":
        cid = state["scope_id"]
        if not sig["course_title"]:
            try:
                r = g.query("MATCH (c:LMSCourse {lms_id:$cid}) RETURN c.title",
                            {"cid": cid}).result_set or []
                if r and r[0][0]:
                    sig["course_title"] = r[0][0]
            except Exception:
                pass
        lm = _load_learner(g, email, cid)
        concepts = (lm.get("concepts") or {})
        sig["learner_turns"] = lm.get("turns", 0)
        sig["focus"] = lm.get("focus", [])[:3]
        sig["strengths"] = lm.get("strengths", [])[:5]
        # weakest engaged concepts (touched but not solid)
        weak = sorted(
            ({"name": n, "mastery": _MASTERY_LABEL[c.get("mastery", 0)]}
             for n, c in concepts.items() if c.get("touched", 0) > 0
             and c.get("mastery", 0) <= 2),
            key=lambda x: x["mastery"])
        sig["weak_engaged"] = weak[:3]
        sig["deadlines"] = _next_deadlines(g, cid)
        sig["central_concepts"] = _central_concepts(g, cid)

    elif surface == "concept":
        key = state["scope_id"]
        # mastery for this concept across the student's learner models
        mastery, course_title = None, ""
        try:
            rows = g.query(
                "MATCH (c:LMSCourse)-[:COVERS]->(k:LMSConcept) "
                "WHERE toLower(k.name) = toLower($key) OR k.name_key = toLower($key) "
                "RETURN k.name AS n, c.title AS ct, c.lms_id AS cid "
                "LIMIT 1", {"key": key}).result_set or []
            if rows:
                sig["concept_name"] = rows[0][0]
                course_title = rows[0][1] or ""
                lm = _load_learner(g, email, rows[0][2] or "")
                cc = (lm.get("concepts") or {}).get(rows[0][0] or "", {})
                if cc:
                    mastery = _MASTERY_LABEL[cc.get("mastery", 0)]
        except Exception as e:
            logger.debug("concept gather failed: %s", e)
        sig["concept_name"] = sig.get("concept_name") or state.get("scope_title") or key
        sig["course_title"] = course_title
        sig["mastery"] = mastery

    else:  # today
        sig["deadlines"] = _next_deadlines(g, None, horizon_days=7.0, limit=4)
        # Real anchors so an "orient" opener leads with actual courses, never
        # an invented deadline.
        try:
            crows = g.query(
                "MATCH (s:Student)-[:ENROLLED_IN]->(c:LMSCourse) "
                "RETURN c.title AS t LIMIT 8").result_set or []
            sig["courses"] = [t for (t,) in crows if t and "wasserman" not in t.lower()][:6]
        except Exception as e:
            logger.debug("today courses pull failed: %s", e)
            sig["courses"] = []
        # weakest concepts across all courses' learner models
        weak_all: list[dict] = []
        try:
            rows = g.query(
                "MATCH (m:CourseLearnerModel {student_email:$e}) "
                "RETURN m.course_lms_id, m.model_json", {"e": email}
            ).result_set or []
            for cid, mj in rows:
                try:
                    lm = json.loads(mj) if mj else {}
                except (TypeError, json.JSONDecodeError):
                    continue
                for n, c in (lm.get("concepts") or {}).items():
                    if c.get("touched", 0) > 0 and c.get("mastery", 0) <= 1:
                        weak_all.append({"name": n})
        except Exception as e:
            logger.debug("today weak pull failed: %s", e)
        sig["weak_engaged"] = weak_all[:4]

    return {"signals": sig, "trace": [f"gather · {surface} signals"]}


# ---------------------------------------------------------------------------
# decide — the priority ladder (product logic in code)
# ---------------------------------------------------------------------------
def _decide(state: InitState) -> tuple[str, str]:
    surface = state["surface"]
    sig = state.get("signals") or {}

    if surface == "course":
        # 1) a live misconception / focus area from a prior session
        for f in sig.get("focus", []):
            if "misconception" in (f.get("why") or "").lower():
                return "fix_misconception", f.get("concept", "")
        # 2) an imminent deadline
        dls = sig.get("deadlines") or []
        if dls:
            return "deadline", dls[0]["title"]
        # 3) resume where they left off
        if sig.get("learner_turns", 0) > 0 and sig.get("focus"):
            return "resume", sig["focus"][0].get("concept", "")
        # 4) shore up a weak engaged concept
        if sig.get("weak_engaged"):
            return "shore_up", sig["weak_engaged"][0]["name"]
        # 5) orient a fresh course around its most central idea
        if sig.get("central_concepts"):
            return "orient", sig["central_concepts"][0]
        return "cold_open", ""

    if surface == "concept":
        m = sig.get("mastery")
        if m in ("unknown", "exposed"):
            return "shore_up_concept", sig.get("concept_name", "")
        if m == "solid":
            return "stretch_concept", sig.get("concept_name", "")
        return "orient_concept", sig.get("concept_name", "")

    # today
    dls = sig.get("deadlines") or []
    if dls:
        return "deadline_today", dls[0]["title"]
    if sig.get("weak_engaged"):
        return "shore_up_today", sig["weak_engaged"][0]["name"]
    return "orient_day", ""


async def decide_node(state: InitState) -> dict:
    move, focus = _decide(state)
    return {"move": move, "move_focus": focus,
            "trace": [f"decide · move={move} focus={focus!r}"]}


# ---------------------------------------------------------------------------
# compose
# ---------------------------------------------------------------------------
async def compose_node(state: InitState) -> dict:
    sig = dict(state.get("signals") or {})
    sig["move_focus"] = state.get("move_focus", "")
    out = await synthesize_opener(
        student_email=state["email"], surface=state["surface"],
        move=state.get("move", "orient"), signals=sig)
    if not out:
        return {"message": "", "quick_replies": [],
                "trace": ["compose · synthesis empty"]}
    return {"message": out.get("message", ""),
            "quick_replies": out.get("quick_replies", []),
            "trace": ["compose · opener ready"]}


# ---------------------------------------------------------------------------
# build + entry
# ---------------------------------------------------------------------------
def _build():
    g = StateGraph(InitState)
    g.add_node("gather", gather_node)
    g.add_node("decide", decide_node)
    g.add_node("compose", compose_node)
    g.add_edge(START, "gather")
    g.add_edge("gather", "decide")
    g.add_edge("decide", "compose")
    g.add_edge("compose", END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def run_initiative(*, email: str, surface: str,
                         scope_id: str = "", scope_title: str = "") -> dict:
    """Produce Dio's opening move for a surface.

    Returns {message, quick_replies, move}.  message is "" when there is
    nothing worth leading with (caller then shows no opener)."""
    if surface not in ("course", "concept", "today"):
        return {"message": "", "quick_replies": [], "move": "none"}
    out = await _graph().ainvoke({
        "email": email, "surface": surface,
        "scope_id": scope_id or "", "scope_title": scope_title or "",
        "trace": [],
    })
    return {"message": out.get("message", ""),
            "quick_replies": out.get("quick_replies", []),
            "move": out.get("move", "")}
