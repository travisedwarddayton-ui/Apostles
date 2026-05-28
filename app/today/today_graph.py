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


async def load_grade_signals(state: TodayState) -> dict:
    """Specific graded items where the headline concept appears in the
    item name — same string-match heuristic as the weak-signal check,
    now surfaced with their actual pct so the today view can show
    "you scored 65% on X (which tests this) → mastering it fixes the
    pattern".

    No direct :LMSGrade → :LMSConcept edge exists today; we match by
    seed token. Future iteration: have Qwen extract concept→item
    edges during synthesis so this becomes a true graph traversal.
    """
    hc = state.get("headline_concept")
    if not hc or not hc.get("course_lms_id"):
        return {"grade_signals": [], "trace": _trace("load_grade_signals", "skip — no headline/course")}
    seed = (hc.get("name") or "").split()[0]
    if not seed:
        return {"grade_signals": [], "trace": _trace("load_grade_signals", "skip — no seed")}
    graph = get_student_graph(state["student_email"])
    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
            ORDER BY g.last_crawled_at DESC LIMIT 6
            """,
            {"cid": hc["course_lms_id"], "seed": seed},
        )
        for row in res.result_set:
            item, pe, pp, letter = row
            try:
                pct = 100.0 * float(pe) / float(pp) if pp else None
            except Exception:
                pct = None
            out.append({
                "item": item,
                "earned": pe, "possible": pp, "letter": letter,
                "pct": round(pct, 1) if pct is not None else None,
                "weak": (pct is not None and pct < 80),
                "gap_to_mastery": round(90.0 - pct, 1) if pct is not None else None,
            })
    except Exception as e:
        logger.debug("grade signals: %s", e)
    return {"grade_signals": out,
            "trace": _trace("load_grade_signals", f"{len(out)} grades")}


async def load_learning_resources(state: TodayState) -> dict:
    """The actual material the student should open to master the
    headline concept. LMSResources MENTIONING the concept, ranked
    by:
      • material_kind priority (syllabus → lecture → reading → other)
      • chunk_count (richer = more to learn from)
      • presence of a usable URL (filters out ghost rows)

    Each row carries enough context for the dashboard to render a
    clickable tile and route into the syllabus / course-material
    viewer without another fetch.
    """
    hc = state.get("headline_concept")
    if not hc:
        return {"learning_resources": [], "trace": _trace("load_learning_resources", "skip")}
    nk = hc.get("key")
    if not nk:
        return {"learning_resources": [], "trace": _trace("load_learning_resources", "skip — no key")}
    graph = get_student_graph(state["student_email"])
    KIND_RANK = {
        "syllabus": 0, "lecture": 1, "reading": 2,
        "assignment": 3, "reference": 4, "exam": 5,
        "other": 6, "": 7, None: 7,
    }
    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, count(ch) AS chunks
            RETURN coalesce(r.resource_id, r.id) AS rid,
                   r.title, r.url, coalesce(r.material_kind, r.kind) AS kind,
                   chunks
            """,
            {"email": state["student_email"], "nk": nk},
        )
        for row in res.result_set:
            rid, title, url, kind, chunks = row
            if not rid:
                continue
            out.append({
                "resource_id": rid,
                "title": title or "(untitled material)",
                "url": url,
                "kind": (kind or "").lower(),
                "chunk_count": int(chunks or 0),
                "thread_id": f"syllabus-{rid}",  # so the dashboard can data-th-jump
            })
    except Exception as e:
        logger.debug("learning resources: %s", e)
    out.sort(key=lambda r: (KIND_RANK.get(r["kind"], 7), -r["chunk_count"]))
    # Cap at 5 — more than that swamps the today surface.
    return {"learning_resources": out[:5],
            "trace": _trace("load_learning_resources", f"{len(out[:5])} of {len(out)} resources")}


async def load_related_concepts(state: TodayState) -> dict:
    """Concepts that co-MENTION the same resources as the headline.
    These are the ideas that cluster with the headline — mastering
    one usually shifts the others. Cap at 3.

    Each row is tagged `weak: true` if the student has lost points on
    a graded item matching the concept's seed token, so the dashboard
    can render them with the same weakness affordance the dock uses.
    """
    hc = state.get("headline_concept")
    if not hc:
        return {"related_concepts": [], "trace": _trace("load_related_concepts", "skip")}
    nk = hc.get("key")
    if not nk:
        return {"related_concepts": [], "trace": _trace("load_related_concepts", "skip — no key")}
    graph = get_student_graph(state["student_email"])
    out: list[dict] = []
    try:
        # Concepts that share a MENTIONING resource with the headline.
        # Filter out the headline itself.
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            MATCH (r)-[:MENTIONS]->(other:LMSConcept)
            WHERE other.name_key <> $nk
              AND other.student_email = $email
            WITH other, count(DISTINCT r) AS cluster_strength
            RETURN other.name, other.name_key, other.description, other.course_lms_id,
                   coalesce(other.mention_count, 0), cluster_strength
            ORDER BY cluster_strength DESC,
                     coalesce(other.mention_count, 0) DESC
            LIMIT 8
            """,
            {"email": state["student_email"], "nk": nk},
        )
        for row in res.result_set:
            name, key, desc, course_lms_id, mc, cs = row
            if not name or not key:
                continue
            is_weak = False
            try:
                seed = (name or "").split()[0]
                if seed and course_lms_id:
                    g = graph.query(
                        """
                        MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                        WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                          AND g.points_possible IS NOT NULL
                          AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                        RETURN count(g)
                        """,
                        {"cid": course_lms_id, "seed": seed},
                    )
                    if g.result_set and int(g.result_set[0][0] or 0) > 0:
                        is_weak = True
            except Exception:
                pass
            out.append({
                "key": key, "name": name,
                "tagline": (desc or "").strip(),
                "cluster_strength": int(cs or 0),
                "mention_count": int(mc or 0),
                "weak": is_weak,
                "thread_id": f"concept-{key}",
            })
    except Exception as e:
        logger.debug("related concepts: %s", e)
    return {"related_concepts": out[:3],
            "trace": _trace("load_related_concepts", f"{len(out[:3])} of {len(out)} related")}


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


def build_today_graph(checkpointer=None):
    g = StateGraph(TodayState)
    g.add_node("load_context",           load_context)
    g.add_node("score_concepts",         score_concepts)
    g.add_node("pick_headline",          pick_headline)
    g.add_node("load_grade_signals",     load_grade_signals)
    g.add_node("load_learning_resources",load_learning_resources)
    g.add_node("load_related_concepts",  load_related_concepts)
    g.add_node("load_schedule",          load_schedule)
    g.add_node("load_asks",              load_asks)
    g.add_node("compose_brief",          compose_brief)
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
    g.add_edge("compose_brief",           END)
    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


# Reducers in TypedDict — `trace` should append across nodes.
# StateGraph's default merge replaces lists wholesale, so we use the
# checkpointer's per-key annotations to accumulate. Cleaner inline:
# we just rebuild trace at the end if a caller cares.


async def run_today_graph(student_email: str, today_iso: str | None = None) -> dict:
    """Synchronous-style invocation used by the /api/today handler.

    Idempotency: each (student, date) gets its own MongoDB thread_id
    so the checkpointer can short-circuit second calls on the same day.
    Composition is also deterministic, so even without the checkpointer
    a second call would produce the same brief.
    """
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    iso = today_iso or datetime.now(timezone.utc).date().isoformat()
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_today_graph(cp)
        config = {
            "configurable": {"thread_id": f"today-{student_email}-{iso}"},
            "recursion_limit": 50,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "today_iso": iso,
            "trace": [],
        }, config=config)
    return out.get("brief") or {
        "date": iso,
        "headline_concept": None,
        "brief": "Brief composition failed; the underlying graph returned nothing.",
        "schedule": [],
        "asks_waiting": [],
        "footnote": "",
        "fallback_reason": "graph_empty",
    }
