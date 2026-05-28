"""TodayBrief LangGraph — composes one student's daily brief.

Replaces the procedural composition that used to live in
app/api/today.py:get_today. Now structured as a LangGraph so:

  • Each composition step is named, traceable, and replaceable. A
    later iteration can swap in a Qwen step between `score_concepts`
    and `compose_brief` without touching the API endpoint or the
    caller's contract.
  • State is checkpointed in MongoDB per (student_email, date). Two
    requests within the same calendar day return the same brief
    without re-scoring — both because composition is deterministic
    (no Qwen on the brief path) and because the checkpointer
    short-circuits the second invocation.
  • Idempotent across re-runs: every node is read-only against the
    student's FalkorDB graph. The graph emits a brief; it never
    writes :LMSConcept or :LMSCourse data back. Safe to invoke from
    a request handler, a worker sweep, or a manual debug session.

Scale notes (10k students):
  • Per-student-graph queries — one student doesn't see another's
    concepts.
  • Result sets bounded by the concept count for one student
    (typically hundreds, sometimes ~2000 for content-rich tracks).
  • No fan-out: today is one student × one date × one brief.
  • Mongo thread_id is `today-{email}-{YYYY-MM-DD}`, so
    LangGraph's checkpointer dedupes identical runs.

Term-relevance rule (the bug this graph is fixing):
  • `active_term_prefixes` = the term codes considered "active" for
    today's brief. Default: current-semester code derived from the
    UTC date. Students between terms get a 2-week grace window
    around term boundaries before flipping; lets a student review
    last term's material during finals week / break.
  • Headline candidates are filtered to courses whose code starts
    with an active prefix.
  • If the active-term filter yields ZERO concepts (a student
    hasn't done much work in the new term yet), we fall back to
    "most recently touched" across all terms rather than picking a
    stale, high-mention concept the student has long since moved
    past.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


# ─── State ─────────────────────────────────────────────────────────────────


class TodayState(TypedDict, total=False):
    # Inputs
    student_email: str
    today_iso: str                      # "YYYY-MM-DD"
    active_term_prefixes: list[str]     # ["SP26", "J26"] etc.
    # Computed
    candidates: list[dict]              # all concepts after term filter
    headline_concept: Optional[dict]
    fallback_reason: Optional[str]      # why we fell back, if we did
    schedule: list[dict]
    upcoming: list[dict]
    asks_waiting: list[dict]
    # Enrichment — load the materials + grades + related concepts the
    # student actually needs to act on the headline.
    grade_signals: list[dict]           # graded items where the concept showed up
    learning_resources: list[dict]      # LMSResources MENTIONING the headline
    related_concepts: list[dict]        # concepts that cluster with the headline
    # Output
    brief: dict
    trace: list[dict]                   # per-node activity log


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


# ─── Helpers ───────────────────────────────────────────────────────────────


def _current_term_prefixes(today: date) -> list[str]:
    """Same date → term-code mapping the courses-workbench endpoint
    uses. Slightly widened around term boundaries so a student
    reviewing for finals in the first days of summer still gets
    spring-term recommendations."""
    yy = today.year % 100
    m, day = today.month, today.day
    # 2-week grace at the start of summer keeps spring concepts
    # primary through the typical finals window.
    if 1 <= m <= 5:
        return [f"SP{yy:02d}", f"J{yy:02d}"]
    if m == 6 and day <= 14:
        return [f"SP{yy:02d}", f"SU{yy:02d}"]
    if 6 <= m <= 7:
        return [f"SU{yy:02d}", f"SP{yy:02d}"]
    return [f"FA{yy:02d}"]


def _score_concept(*, mention_count: int, breadth: int, is_weak: bool,
                   has_assessment: bool, age_days: float) -> float:
    """Composite yield score.
    Tunable in one place — every concept in every thread runs through
    this so the per-thread heuristics stay consistent."""
    score = float(mention_count) + float(breadth)
    if is_weak:
        score += 3.0          # student lost points → high yield
    elif has_assessment:
        score += 2.0          # at least relevant to a graded item
    # Mild recency boost — caps at +1.5 for "touched today"
    if age_days is not None and age_days >= 0:
        score += max(0.0, 1.5 - (age_days / 14.0))
    return round(score, 3)


def _age_days(last_seen: Any, now: datetime) -> float:
    if not last_seen:
        return 999.0
    try:
        s = str(last_seen).replace("Z", "+00:00")
        t = datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return max(0.0, (now - t).total_seconds() / 86400.0)
    except Exception:
        return 999.0


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_context(state: TodayState) -> dict:
    """Initialise inputs: date + active term prefixes. Pure — no graph IO."""
    today_iso = state.get("today_iso") or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(today_iso).date()
    return {
        "today_iso": today_iso,
        "active_term_prefixes": _current_term_prefixes(today_dt),
        "trace": _trace("load_context", f"date={today_iso} terms={_current_term_prefixes(today_dt)}"),
    }


async def score_concepts(state: TodayState) -> dict:
    """Score every concept for THIS student's graph. Filter to active
    terms, then rank by composite yield."""
    email = state["student_email"]
    prefixes = state.get("active_term_prefixes") or []
    graph = get_student_graph(email)

    # One query → all concept rows + per-concept resource breadth +
    # last_seen_at + the course's term-code so we can filter inline.
    rows = graph.query(
        """
        MATCH (k:LMSConcept)
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS breadth
        OPTIONAL MATCH (c:LMSCourse) WHERE c.lms_id = k.course_lms_id
        RETURN k.name, k.name_key, k.description, k.course_lms_id,
               coalesce(k.mention_count, 0) AS mc, breadth,
               k.last_seen_at, c.code, c.title
        """,
        {},
    )

    now = datetime.now(timezone.utc)
    candidates: list[dict] = []
    fallback_pool: list[dict] = []

    for row in rows.result_set:
        name, key, desc, course_lms_id, mc, breadth, last_seen, c_code, c_title = row
        if not name or not key:
            continue
        c_code_upper = (c_code or "").upper()
        in_active_term = any(c_code_upper.startswith(p) for p in prefixes)

        # Weak / assessment signals — gated per-concept by name-token match.
        is_weak = False
        has_assessment = False
        try:
            seed = (name or "").split()[0]
            if seed and course_lms_id:
                g = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                    RETURN count(g),
                           sum(CASE WHEN g.points_possible IS NOT NULL
                                    AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                                    THEN 1 ELSE 0 END)
                    """,
                    {"cid": course_lms_id, "seed": seed},
                )
                if g.result_set:
                    total, weak_n = g.result_set[0]
                    has_assessment = (int(total or 0) > 0)
                    is_weak = (int(weak_n or 0) > 0)
        except Exception:
            pass

        age = _age_days(last_seen, now)
        score = _score_concept(
            mention_count=int(mc or 0),
            breadth=int(breadth or 0),
            is_weak=is_weak,
            has_assessment=has_assessment,
            age_days=age,
        )
        rec = {
            "name": name, "key": key,
            "tagline": (desc or "").strip(),
            "course_lms_id": course_lms_id,
            "course_code": c_code, "course_title": c_title,
            "mention_count": int(mc or 0),
            "resource_breadth": int(breadth or 0),
            "weak": is_weak,
            "has_assessment": has_assessment,
            "age_days": round(age, 1),
            "score": score,
            "in_active_term": in_active_term,
        }
        if in_active_term:
            candidates.append(rec)
        fallback_pool.append(rec)

    candidates.sort(key=lambda c: c["score"], reverse=True)
    fallback_pool.sort(key=lambda c: (c["score"] - (0.05 * c["age_days"])), reverse=True)

    return {
        "candidates": candidates,
        "_fallback_pool": fallback_pool,    # internal — drops at compose
        "trace": _trace(
            "score_concepts",
            f"active-term={len(candidates)} all={len(fallback_pool)}",
        ),
    }


async def pick_headline(state: TodayState) -> dict:
    """Pick THE concept for today. Active-term first; fall back to the
    most recently touched concept regardless of term if the active-term
    pool is empty.

    This is exactly the fix for the bug — without the active-term gate
    we'd surface Fall 2025 Music Fundamentals concepts in May 2026,
    when the student is finishing Spring 2026.
    """
    candidates = state.get("candidates") or []
    fallback_pool = state.get("_fallback_pool") or []
    if candidates:
        headline = candidates[0]
        return {"headline_concept": headline, "fallback_reason": None,
                "trace": _trace("pick_headline",
                                f"{headline['name']} score={headline['score']} term=active")}
    # Fallback: nothing in active terms. Pick the most-recently-touched
    # concept the student has any signal for. The brief will explain
    # that we fell back.
    if fallback_pool:
        # Most recent first
        head = sorted(fallback_pool, key=lambda c: c["age_days"])[0]
        return {
            "headline_concept": head,
            "fallback_reason": "no_active_term_concepts",
            "trace": _trace("pick_headline",
                            f"FALLBACK to {head['name']} (age={head['age_days']}d)"),
        }
    return {"headline_concept": None,
            "fallback_reason": "no_concepts_at_all",
            "trace": _trace("pick_headline", "no concepts")}


# ── enrichment delegating to shared helpers ───────────────────────────────
# Identical data shape in concept_deepdive_graph and any future surface —
# see app/concepts/enrichment.py for the underlying Cypher.

async def load_grade_signals(state: TodayState) -> dict:
    from app.concepts.enrichment import grade_signals_for_concept
    hc = state.get("headline_concept") or {}
    rows = await grade_signals_for_concept(
        student_email=state["student_email"],
        concept_name=hc.get("name") or "",
        course_lms_id=hc.get("course_lms_id"),
    )
    return {"grade_signals": rows,
            "trace": _trace("load_grade_signals", f"{len(rows)} grades")}


async def load_learning_resources(state: TodayState) -> dict:
    from app.concepts.enrichment import learning_resources_for_concept
    hc = state.get("headline_concept") or {}
    rows = await learning_resources_for_concept(
        student_email=state["student_email"],
        concept_key=hc.get("key") or "",
    )
    return {"learning_resources": rows,
            "trace": _trace("load_learning_resources", f"{len(rows)} resources")}


async def load_related_concepts(state: TodayState) -> dict:
    from app.concepts.enrichment import related_concepts_of
    hc = state.get("headline_concept") or {}
    rows = await related_concepts_of(
        student_email=state["student_email"],
        concept_key=hc.get("key") or "",
    )
    return {"related_concepts": rows,
            "trace": _trace("load_related_concepts", f"{len(rows)} related")}


async def load_schedule(state: TodayState) -> dict:
    """Today's class meetings + assignment due dates, with a fall-back
    to the next-7-day window if today is empty (between-terms case).

    Property names track LMSCalendarEvent's real schema: `start` and
    `end` (NOT `start_at` — older query had this wrong and silently
    returned zero rows for every student).
    """
    email = state["student_email"]
    iso = state["today_iso"]
    graph = get_student_graph(email)

    today_rows: list[dict] = []
    upcoming_rows: list[dict] = []
    today_date = datetime.fromisoformat(iso).date()
    horizon_iso = (today_date + timedelta(days=14)).isoformat()

    # Today's class meetings
    try:
        cal = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start STARTS WITH $iso
            RETURN e.start, e.title, c.code, c.title, e.location
            ORDER BY e.start ASC
            """,
            {"iso": iso},
        )
        for row in cal.result_set:
            start, title, code, course_title, loc = row
            today_rows.append({
                "time": (str(start) or "")[11:16] or "00:00",
                "name": f"{(code or '').lower()} · {(course_title or '').lower()}",
                "sub": (loc or title or ""),
                "kind": "class",
            })
    except Exception as e:
        logger.debug("today class lookup failed: %s", e)

    # Today's assignment due dates
    try:
        asg = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date STARTS WITH $iso
            RETURN a.title, c.code, a.due_date
            ORDER BY a.due_date ASC
            """,
            {"iso": iso},
        )
        for row in asg.result_set:
            atitle, code, due = row
            today_rows.append({
                "time": (str(due) or "")[11:16] or "23:59",
                "name": f"submit {atitle}" + (f" · {(code or '').lower()}" if code else ""),
                "sub": "due tonight",
                "kind": "submit",
            })
    except Exception as e:
        logger.debug("today asg lookup failed: %s", e)

    today_rows.sort(key=lambda r: r["time"])

    # When today has no scheduled work, pivot the section to "next up"
    # so the surface stays useful even between terms. Bound to a
    # 14-day horizon so we don't surface stale events from past terms.
    if not today_rows:
        try:
            up_cal = graph.query(
                """
                MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
                WHERE e.start > $iso AND e.start < $horizon
                RETURN e.start, e.title, c.code, c.title, e.location
                ORDER BY e.start ASC LIMIT 6
                """,
                {"iso": iso, "horizon": horizon_iso},
            )
            for row in up_cal.result_set:
                start, title, code, course_title, loc = row
                s = str(start) or ""
                upcoming_rows.append({
                    "time": s[:10] + " " + s[11:16],
                    "name": f"{(code or '').lower()} · {(course_title or '').lower()}",
                    "sub": (loc or title or ""),
                    "kind": "class",
                })
        except Exception as e:
            logger.debug("upcoming class lookup failed: %s", e)
        try:
            up_asg = graph.query(
                """
                MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
                WHERE a.due_date > $iso AND a.due_date < $horizon
                RETURN a.title, c.code, a.due_date
                ORDER BY a.due_date ASC LIMIT 6
                """,
                {"iso": iso, "horizon": horizon_iso},
            )
            for row in up_asg.result_set:
                atitle, code, due = row
                d = str(due) or ""
                upcoming_rows.append({
                    "time": d[:10] + " " + d[11:16],
                    "name": f"submit {atitle}" + (f" · {(code or '').lower()}" if code else ""),
                    "sub": "upcoming",
                    "kind": "submit",
                })
        except Exception as e:
            logger.debug("upcoming asg lookup failed: %s", e)
        upcoming_rows.sort(key=lambda r: r["time"])

    return {
        "schedule": today_rows,
        "upcoming": upcoming_rows,
        "trace": _trace("load_schedule",
                        f"today={len(today_rows)} upcoming={len(upcoming_rows)}"),
    }


async def load_asks(state: TodayState) -> dict:
    """Pending decisions surfaced by the alert engine."""
    email = state["student_email"]
    graph = get_student_graph(email)
    out: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (a:StudentAlert)
            WHERE coalesce(a.status, "pending") = "pending"
            RETURN a.title, a.body, a.kind
            ORDER BY a.created_at DESC LIMIT 4
            """,
            {},
        )
        for row in rows.result_set:
            title, body, kind = row
            out.append({"q": (title or body or "").strip(),
                        "sub": kind or "",
                        "actions": ["yes", "not yet"]})
    except Exception as e:
        logger.debug("asks lookup failed: %s", e)
    return {"asks_waiting": out, "trace": _trace("load_asks", f"{len(out)} asks")}


async def compose_brief(state: TodayState) -> dict:
    """Deterministic brief composition from the headline + signals.
    No Qwen on this path — fast, reproducible. Open-ended commentary
    lives on the today/chat side.
    """
    hc = state.get("headline_concept")
    reason = state.get("fallback_reason")
    prefixes = state.get("active_term_prefixes") or []
    schedule = state.get("schedule") or []
    upcoming = state.get("upcoming") or []
    asks = state.get("asks_waiting") or []

    if hc is None:
        brief_text = (
            "No concepts indexed yet. Open a course thread to start "
            "building the semantic layer — the daily brief gets sharper "
            "the more material is ingested."
        )
    elif reason == "no_active_term_concepts":
        course = (hc.get("course_code") or "").upper() or hc.get("course_title") or ""
        brief_text = (
            f"You're between terms — nothing's been indexed yet for "
            f"{', '.join(prefixes) or 'this term'}. The most recent concept "
            f"you've worked on is <em>{hc['name']}</em>"
            + (f" from {course}" if course else "")
            + (". Revisit it while the new term spins up, or open a course thread to seed the next batch.")
        )
    else:
        course = (hc.get("course_code") or "").upper() or ""
        course_phrase = f" ({course})" if course else ""
        if hc.get("weak"):
            why = (
                f" You've lost points on it before — same pattern each time. "
                f"Fix the pattern now and it stops bleeding points on every "
                f"future assessment in this course."
            )
        elif hc.get("has_assessment"):
            why = (
                f" It's already shown up in graded work in this course, and "
                f"the rest of today builds on it."
            )
        elif hc.get("score", 0) >= 5:
            why = (
                f" It shows up across {int(hc['score'])} signals in your "
                f"indexed material — load-bearing for the work in front of you."
            )
        else:
            why = " It's the freshest signal in your indexed material right now."
        brief_text = (
            f"Today, the work that matters is <em>{hc['name']}</em>{course_phrase}.{why}"
        )

    footnote = (
        "I composed this brief by reading across your courses: gradebook, "
        "indexed materials, schedule. Headline picked by yield: "
        "weakness × upcoming-assessment × signal density × recency. "
        f"Active terms today: {', '.join(prefixes) or '—'}."
    )
    return {
        "brief": {
            "date": state["today_iso"],
            "headline_concept": hc,
            "brief": brief_text,
            "schedule": schedule,
            "upcoming": upcoming,
            "asks_waiting": asks,
            "footnote": footnote,
            "fallback_reason": reason,
            "active_term_prefixes": prefixes,
            # Enrichment — surfaced so the today view can render
            # actionable tiles + chips instead of just narrative text.
            "grade_signals":       state.get("grade_signals") or [],
            "learning_resources":  state.get("learning_resources") or [],
            "related_concepts":    state.get("related_concepts") or [],
        },
        "trace": _trace("compose_brief", f"chars={len(brief_text)}"),
    }


# ─── Graph factory ─────────────────────────────────────────────────────────


async def synthesize_engineered_today(state: TodayState) -> dict:
    """Qwen-synthesised today plan — symmetric to the weekly plan.
    Reads the same student-specific signals compose_brief just put
    into state and produces:
      {headline, why_this_today, three_actions, prep_for_class, summary_md}

    Cached by content hash in Mongo so refreshes cost zero LLM tokens
    until any input signal drifts (new grade, deadline, announcement,
    or just a new calendar day)."""
    from app.today.today_plan_synthesis import synthesize_today_plan
    brief = state.get("brief") or {}
    if not brief:
        return {"trace": _trace("synthesize_engineered_today", "no brief")}
    try:
        plan = await synthesize_today_plan(state["student_email"], brief)
    except Exception as e:
        logger.warning("engineered today synthesis failed: %s", e)
        plan = None
    if plan:
        brief["engineered_today"] = plan
    return {"brief": brief,
            "trace": _trace("synthesize_engineered_today",
                            "attached" if plan else "skipped")}


def build_today_graph(checkpointer=None):
    g = StateGraph(TodayState)
    g.add_node("load_context",                load_context)
    g.add_node("score_concepts",              score_concepts)
    g.add_node("pick_headline",               pick_headline)
    g.add_node("load_grade_signals",          load_grade_signals)
    g.add_node("load_learning_resources",     load_learning_resources)
    g.add_node("load_related_concepts",       load_related_concepts)
    g.add_node("load_schedule",               load_schedule)
    g.add_node("load_asks",                   load_asks)
    g.add_node("compose_brief",               compose_brief)
    g.add_node("synthesize_engineered_today", synthesize_engineered_today)
    g.add_edge(START, "load_context")
    g.add_edge("load_context",            "score_concepts")
    g.add_edge("score_concepts",          "pick_headline")
    # Enrichment chain — each node anchored on the headline picked above.
    # Sequential not parallel: the per-student-graph reads are fast and
    # keeping it sequential avoids three concurrent FalkorDB connections
    # per request when this fan-out hits 10k students.
    g.add_edge("pick_headline",           "load_grade_signals")
    g.add_edge("load_grade_signals",      "load_learning_resources")
    g.add_edge("load_learning_resources", "load_related_concepts")
    g.add_edge("load_related_concepts",   "load_schedule")
    g.add_edge("load_schedule",           "load_asks")
    g.add_edge("load_asks",               "compose_brief")
    g.add_edge("compose_brief",           "synthesize_engineered_today")
    g.add_edge("synthesize_engineered_today", END)
    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


# Reducers in TypedDict — `trace` should append across nodes.
# StateGraph's default merge replaces lists wholesale, so we use the
# checkpointer's per-key annotations to accumulate. Cleaner inline:
# we just rebuild trace at the end if a caller cares.


async def run_today_graph(student_email: str, today_iso: str | None = None) -> dict:
    """Synchronous-style invocation used by the /api/today handler.

    This graph is a READ-ONLY view composer — it queries the student's
    graph, scores concepts, picks a headline, calls Qwen for the
    engineered_today synthesis, and returns the composed brief. It is
    NOT a resumable workflow.  We deliberately drop the LangGraph
    checkpointer here:

      * Without a graph-level checkpointer, any change to the graph
        shape (new loader, new state field, new node in the chain)
        takes effect on the NEXT request.  No manual `vN` thread-id
        bumps, no orphaned checkpoint pollution.

      * The expensive part (the Qwen call inside
        synthesize_engineered_today) has its own Mongo cache keyed on
        the content hash of its inputs.  Same student same data → same
        cached plan (free).  Data drifts (new grade, new deadline,
        rollover to tomorrow) → hash changes → fresh synthesis.

      * The cheap part (Falkor reads) takes ~50ms total.  Re-running
        per request is invisible at student-load.

    This is the same shape every view graph (today / reports /
    course-detail) is now built on.  Resumable WRITE pipelines
    (calendar / resource / discussion-deadline extraction) still use
    the checkpointer — they actually need resumability.
    """
    iso = today_iso or datetime.now(timezone.utc).date().isoformat()
    graph = build_today_graph()
    out = await graph.ainvoke({
        "student_email": student_email,
        "today_iso": iso,
        "trace": [],
    }, config={"recursion_limit": 50})
    return out.get("brief") or {
        "date": iso,
        "headline_concept": None,
        "brief": "Brief composition failed; the underlying graph returned nothing.",
        "schedule": [],
        "asks_waiting": [],
        "footnote": "",
        "fallback_reason": "graph_empty",
    }
