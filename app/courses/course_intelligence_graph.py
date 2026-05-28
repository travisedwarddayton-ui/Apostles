"""CourseIntelligence LangGraph — composes one course's detail page.

The v5 course thread (click "Intro to Song Analysis" in the dock) opens
a view that needs: course meta, the 2x2 "doors" (concepts most worth
opening), the materials grid, a footnote with source counts, and a
chat panel. This graph composes the structured fields; chat is the
existing /api/courses/{lms_id}/chat path.

Keyed by (student_email, lms_id). Two opens of the same course within
a session hit the same Mongo checkpoint and return identical payloads.

Read-only against the student's FalkorDB graph.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.falkordb_helpers import node_props
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class CourseState(TypedDict, total=False):
    student_email: str
    lms_id: str
    course: Optional[dict]
    modules: list[dict]
    standalone_assignments: list[dict]
    grades: list[dict]
    announcements: list[dict]
    discussions: list[dict]
    intelligence: dict        # doors + trail + footnote
    chunk_count: int
    concept_count: int
    # Enrichment — course-scoped versions of today/concept enrichment.
    # weak_grades = items in THIS course where the student lost points
    # high_leverage_materials = resources covering the most door-concepts
    weak_grades: list[dict]
    high_leverage_materials: list[dict]
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _letter_for_pct(pct: float | None) -> str | None:
    if pct is None: return None
    if pct >= 93: return "A"
    if pct >= 90: return "A-"
    if pct >= 87: return "B+"
    if pct >= 83: return "B"
    if pct >= 80: return "B-"
    if pct >= 77: return "C+"
    if pct >= 73: return "C"
    if pct >= 70: return "C-"
    if pct >= 67: return "D+"
    if pct >= 63: return "D"
    if pct >= 60: return "D-"
    return "F"


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_course(state: CourseState) -> dict:
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lid})
        RETURN c.lms_id, c.title, c.code, c.term, c.instructor, c.color,
               c.lms_url, c.credits, c.description
        """,
        {"email": email, "lid": lid},
    )
    if not res.result_set:
        return {"course": None,
                "trace": _trace("load_course", f"{lid} NOT FOUND")}
    r = res.result_set[0]
    return {
        "course": {
            "lms_id": r[0], "title": r[1], "code": r[2], "term": r[3],
            "instructor": r[4], "color": r[5] or "#57068C",
            "lms_url": r[6], "credits": r[7], "description": r[8],
        },
        "trace": _trace("load_course", f"{r[2]} {r[1]}"),
    }


async def load_modules(state: CourseState) -> dict:
    if not state.get("course"): return {}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(item)
            WHERE item:LMSResource OR item:LMSAssignment
        OPTIONAL MATCH (item)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, item, count(ch) AS chunks
        ORDER BY coalesce(item.position, 9999),
                 coalesce(item.resource_id, item.lms_id)
        WITH m, collect({
            kind: labels(item)[0],
            id: coalesce(item.resource_id, item.lms_id),
            title: coalesce(item.title, item.name),
            due_date: item.due_date,
            html_url: item.html_url, url: item.url,
            material_kind: item.material_kind,
            resource_type: item.resource_type,
            points: item.points, chunk_count: chunks
        }) AS items
        RETURN m.lms_id, m.title, m.position, items
        ORDER BY coalesce(m.position, 9999) ASC, m.title ASC
        """,
        {"lid": lid},
    )
    mods = []
    for row in res.result_set:
        items = [it for it in (row[3] or []) if it and it.get("kind") and it.get("id")]
        for it in items:
            it["lms_id"] = it["id"]
        mods.append({
            "lms_id": row[0], "title": row[1] or "(untitled module)",
            "position": row[2] or 0, "items": items, "item_count": len(items),
        })

    sa_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE NOT (a)<-[:HAS_ITEM]-(:LMSModule)
        RETURN a.lms_id, a.title, a.due_date, a.html_url, a.points
        ORDER BY a.due_date DESC
        """,
        {"lid": lid},
    )
    standalone = [
        {"kind": "LMSAssignment", "id": x[0], "lms_id": x[0], "title": x[1],
         "due_date": x[2], "html_url": x[3], "points": x[4]}
        for x in sa_res.result_set
    ]
    return {
        "modules": mods,
        "standalone_assignments": standalone,
        "trace": _trace("load_modules", f"{len(mods)} mods · {len(standalone)} standalone asgs"),
    }


async def load_secondary(state: CourseState) -> dict:
    """Announcements, discussions, grades — surfaced in the course
    detail's secondary panel even if doors are the headline."""
    if not state.get("course"): return {}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)

    announcements = []
    discussions = []
    grades = []
    try:
        an = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            RETURN an.lms_id, an.title, an.posted_at, an.body_html, an.body_plain
            ORDER BY an.posted_at DESC LIMIT 50
            """, {"lid": lid})
        announcements = [
            {"lms_id": x[0], "title": x[1] or "(announcement)",
             "posted_at": str(x[2]) if x[2] else None,
             "body_html": x[3], "body_plain": x[4]}
            for x in an.result_set
        ]
    except Exception as e: logger.debug("announcements: %s", e)
    try:
        dr = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_DISCUSSION]->(d:LMSDiscussion)
            RETURN d.lms_id, d.title, d.posted_at, d.html_url
            ORDER BY d.posted_at DESC LIMIT 50
            """, {"lid": lid})
        discussions = [
            {"lms_id": x[0], "title": x[1],
             "posted_at": str(x[2]) if x[2] else None, "html_url": x[3]}
            for x in dr.result_set
        ]
    except Exception as e: logger.debug("discussions: %s", e)
    try:
        gr = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade,
                   g.last_crawled_at
            ORDER BY g.last_crawled_at DESC
            """, {"lid": lid})
        grades = [
            {"item": x[0], "earned": x[1], "possible": x[2], "letter": x[3],
             "ts": str(x[4]) if x[4] else None}
            for x in gr.result_set
        ]
    except Exception as e: logger.debug("grades: %s", e)

    return {
        "announcements": announcements,
        "discussions": discussions,
        "grades": grades,
        "trace": _trace("load_secondary",
                        f"ann={len(announcements)} disc={len(discussions)} grd={len(grades)}"),
    }


async def score_doors(state: CourseState) -> dict:
    """Top 4 concepts to surface as 'doors', plus the trail-chip
    candidates that follow. Same composite score as today_graph's
    headline picker (so the headline and the door rankings stay
    coherent across surfaces)."""
    if not state.get("course"): return {"intelligence": {"doors": [], "trail": [], "footnote": {}}}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)

    res = graph.query(
        """
        MATCH (k:LMSConcept) WHERE k.course_lms_id = $lid
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS resource_breadth
        RETURN k.name, k.description, coalesce(k.mention_count, 0) AS mc,
               resource_breadth, k.last_seen_at
        ORDER BY (coalesce(k.mention_count, 0) + resource_breadth) DESC,
                 k.last_seen_at DESC
        LIMIT 12
        """,
        {"lid": lid},
    )
    from datetime import timedelta
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    ranked = []
    for row in res.result_set:
        name, desc, mc, breadth, last_seen = row
        ls = str(last_seen) if last_seen else ""
        is_recent = bool(ls and ls > recent_cutoff)
        ranked.append({
            "name": name or "(unnamed concept)",
            "description": (desc or "").strip(),
            "mention_count": int(mc or 0),
            "resource_breadth": int(breadth or 0),
            "last_seen_at": ls or None,
            "is_recent": is_recent,
        })

    doors = []
    for k in ranked[:4]:
        score = k["mention_count"] + k["resource_breadth"]
        if k["resource_breadth"] >= 3 and k["mention_count"] <= 2:
            state_tag, why = "weak", f"appears in {k['resource_breadth']} of your sources"
        elif k["is_recent"]:
            state_tag, why = "now", "in your most recent materials"
        elif score >= 3:
            state_tag, why = "", f"mentioned {score} time{'s' if score != 1 else ''} in this course"
        else:
            state_tag, why = "", "from your indexed material"
        doors.append({
            "name": k["name"],
            "frame": k["description"] or "Open this idea — the coach has every source that mentions it.",
            "why": why, "state": state_tag,
        })

    trail = [
        {"name": k["name"],
         "context": f"{k['resource_breadth']} sources" if k["resource_breadth"] >= 3
                    else f"mentioned {k['mention_count']}×" if k["mention_count"] >= 2
                    else "indexed"}
        for k in ranked[4:12]
    ]

    return {
        "intelligence": {"doors": doors, "trail": trail, "footnote": {}},
        "trace": _trace("score_doors", f"{len(doors)} doors / {len(trail)} trail"),
    }


async def compose_footnote(state: CourseState) -> dict:
    """Source counts for the italic "I'm reading from N lectures, M
    readings…" footer. Kept in its own node so the door + materials
    composition above can fail without taking the footnote down."""
    if not state.get("course"):
        return {"chunk_count": 0, "concept_count": 0}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    mods = state.get("modules") or []
    grades = state.get("grades") or []

    def _scalar(q):
        try: return int(graph.query(q, {"lid": lid}).result_set[0][0] or 0)
        except Exception: return 0
    chunk_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->"
        "(r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk) RETURN count(DISTINCT ch)"
    )
    concept_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid}) "
        "MATCH (c)-[:HAS_MODULE|HAS_ASSIGNMENT*1..3]->()-[:MENTIONS]->(k:LMSConcept) "
        "RETURN count(DISTINCT k)"
    )

    src_counts: dict = {}
    try:
        for kind, count in graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            RETURN coalesce(r.material_kind, '(other)') AS kind, count(DISTINCT r) AS n
            """, {"lid": lid}).result_set:
            src_counts[kind or "other"] = int(count or 0)
    except Exception: pass

    intel = state.get("intelligence") or {}
    intel["footnote"] = {
        "by_kind": src_counts,
        "graded_items": len(grades),
        "modules": len(mods),
        "chunks": chunk_count,
        "concepts": concept_count,
    }
    return {
        "intelligence": intel,
        "chunk_count": chunk_count,
        "concept_count": concept_count,
        "trace": _trace("compose_footnote",
                        f"chunks={chunk_count} concepts={concept_count}"),
    }


async def load_weak_grades(state: CourseState) -> dict:
    """Graded items in THIS course where the student scored below 80% —
    the items where they're actually bleeding points. Different from
    `grades` (which is the full list); this surfaces the action-worthy
    subset.

    Returns the top 5 by gap-to-mastery (worst first), with the same
    pill-shape the today + concept views consume.
    """
    if not state.get("course"):
        return {"weak_grades": [], "trace": _trace("load_weak_grades", "skip")}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
              AND toFloat(g.points_possible) > 0
              AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade,
                   toFloat(g.points_earned) / toFloat(g.points_possible) AS frac
            ORDER BY frac ASC LIMIT 5
            """,
            {"lid": lid},
        )
        for row in res.result_set:
            item, pe, pp, letter, frac = row
            pct = round(100.0 * float(frac), 1) if frac is not None else None
            out.append({
                "item": item,
                "earned": pe, "possible": pp, "letter": letter,
                "pct": pct,
                "weak": True,
                "gap_to_mastery": round(90.0 - pct, 1) if pct is not None else None,
            })
    except Exception as e:
        logger.debug("weak grades: %s", e)
    return {"weak_grades": out,
            "trace": _trace("load_weak_grades", f"{len(out)} below-80")}


async def load_high_leverage_materials(state: CourseState) -> dict:
    """Resources that MENTION the MOST door-concepts. Opening one of
    these teaches several headline ideas at once — high yield per click.

    Different from concept-scoped `learning_resources` (which picks
    materials that mention ONE concept): here we count co-mentions
    across the door set so the materials are course-wide load-bearing.

    Falls back to the top-chunk materials if the doors list is empty.
    """
    if not state.get("course"):
        return {"high_leverage_materials": [], "trace": _trace("load_high_leverage_materials", "skip")}
    email = state["student_email"]
    lid = state["lms_id"]
    intel = state.get("intelligence") or {}
    doors = intel.get("doors") or []
    door_names = [d["name"] for d in doors if d.get("name")]
    graph = get_student_graph(email)

    # No doors yet → skip. The today view's enrichment + concept view
    # already cover the per-concept material recommendation.
    if not door_names:
        return {"high_leverage_materials": [],
                "trace": _trace("load_high_leverage_materials", "no doors")}

    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept)
            WHERE k.student_email = $email
              AND k.course_lms_id = $lid
              AND k.name IN $names
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, count(DISTINCT k) AS doors_covered, count(ch) AS chunks
            WHERE doors_covered >= 1
            RETURN coalesce(r.resource_id, r.id) AS rid,
                   r.title, r.url, coalesce(r.material_kind, r.kind) AS kind,
                   chunks, doors_covered
            ORDER BY doors_covered DESC, chunks DESC LIMIT 5
            """,
            {"email": email, "lid": lid, "names": door_names},
        )
        for row in res.result_set:
            rid, title, url, kind, chunks, dc = row
            if not rid:
                continue
            out.append({
                "resource_id": rid,
                "title": title or "(untitled material)",
                "url": url,
                "kind": (kind or "").lower(),
                "chunk_count": int(chunks or 0),
                "doors_covered": int(dc or 0),
                "thread_id": f"syllabus-{rid}",
            })
    except Exception as e:
        logger.debug("high-leverage materials: %s", e)
    return {"high_leverage_materials": out,
            "trace": _trace("load_high_leverage_materials",
                            f"{len(out)} across {len(door_names)} doors")}


async def emit(state: CourseState) -> dict:
    if not state.get("course"):
        return {"payload": None, "trace": _trace("emit", "404 — no course")}
    mods = state.get("modules") or []
    sa = state.get("standalone_assignments") or []
    return {
        "payload": {
            "course": state["course"],
            "modules": mods,
            "standalone_assignments": sa,
            "announcements": state.get("announcements") or [],
            "discussions": state.get("discussions") or [],
            "grades": state.get("grades") or [],
            "chunk_count": int(state.get("chunk_count") or 0),
            "concept_count": int(state.get("concept_count") or 0),
            "module_count": len(mods),
            "resource_count": sum(1 for m in mods for it in m["items"] if it["kind"] == "LMSResource"),
            "assignment_count": sum(1 for m in mods for it in m["items"] if it["kind"] == "LMSAssignment") + len(sa),
            "intelligence": state.get("intelligence") or {"doors": [], "trail": [], "footnote": {}},
            # Enrichment surfaces — same data shapes as today / concept,
            # so .grade-pill + .mat-tile-today CSS renders them identically.
            "weak_grades": state.get("weak_grades") or [],
            "high_leverage_materials": state.get("high_leverage_materials") or [],
        },
        "trace": _trace("emit", "ok"),
    }


def build_course_graph(checkpointer=None):
    g = StateGraph(CourseState)
    g.add_node("load_course",                 load_course)
    g.add_node("load_modules",                load_modules)
    g.add_node("load_secondary",              load_secondary)
    g.add_node("score_doors",                 score_doors)
    g.add_node("compose_footnote",            compose_footnote)
    g.add_node("load_weak_grades",            load_weak_grades)
    g.add_node("load_high_leverage_materials",load_high_leverage_materials)
    g.add_node("emit",                        emit)
    g.add_edge(START, "load_course")
    g.add_edge("load_course",                  "load_modules")
    g.add_edge("load_modules",                 "load_secondary")
    g.add_edge("load_secondary",               "score_doors")
    g.add_edge("score_doors",                  "compose_footnote")
    # Enrichment runs AFTER score_doors because high-leverage materials
    # are ranked by how many doors they cover.
    g.add_edge("compose_footnote",             "load_weak_grades")
    g.add_edge("load_weak_grades",             "load_high_leverage_materials")
    g.add_edge("load_high_leverage_materials", "emit")
    g.add_edge("emit",                         END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_course_graph(student_email: str, lms_id: str) -> dict | None:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_course_graph(cp)
        config = {
            "configurable": {"thread_id": f"course-{student_email}-{lms_id}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "lms_id": lms_id,
            "trace": [],
        }, config=config)
    return out.get("payload")
