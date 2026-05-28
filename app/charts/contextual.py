"""Contextual chart composers.

Build small JSON chart specs from the student's graph data so the
dashboard can render data-grounded mini-charts alongside chat responses.
No Plotly, no agent-supplied Cypher — every spec is shaped by a fixed
query against the student's FalkorDB so the frontend's tiny SVG
renderer can paint it in ~50px of header space.

Idempotent: same (student_email, scope) → same charts.

Spec shape:
  {
    "id": str,              # stable identifier so the renderer can key on it
    "type": "bars"|"dots"|"donut",
    "title": str,           # e.g. "// recent grades"
    "subtitle": str,        # optional one-line context
    "rows": [
      { "label": str, "value": float, "weak": bool?, "x": int? }
    ],
    "y_max": float?,        # optional explicit ceiling
    "threshold": float?,    # optional reference line (e.g. mastery=90)
  }
"""

from __future__ import annotations

import logging
from typing import Any

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


def _safe_pct(earned, possible) -> float | None:
    try:
        if possible is None:
            return None
        pp = float(possible)
        if pp <= 0:
            return None
        return round(100.0 * float(earned) / pp, 1)
    except Exception:
        return None


def course_charts(*, student_email: str, course_lms_id: str) -> list[dict[str, Any]]:
    """Two charts for a course-detail panel:
       1. recent grades trajectory (bars, weak < 80)
       2. concept coverage — top concepts by mention_count vs breadth (dots)"""
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []

    # ── Chart 1: recent grades ──────────────────────────────────────────
    grades: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
            RETURN g.item_name, g.points_earned, g.points_possible,
                   g.last_crawled_at
            ORDER BY g.last_crawled_at DESC LIMIT 10
            """,
            {"cid": course_lms_id},
        )
        for row in res.result_set:
            item, pe, pp, _when = row
            pct = _safe_pct(pe, pp)
            if pct is None:
                continue
            grades.append({
                "label": (item or "").strip()[:24],
                "value": pct,
                "weak": pct < 80,
            })
    except Exception as e:
        logger.debug("course_charts.grades: %s", e)
    if grades:
        # Reverse so oldest → newest reads left-to-right.
        grades.reverse()
        avg = round(sum(r["value"] for r in grades) / len(grades), 1)
        weak_n = sum(1 for r in grades if r["weak"])
        charts.append({
            "id": "grade-trajectory",
            "type": "bars",
            "title": "// recent grades",
            "subtitle": f"avg {avg}% across last {len(grades)} graded items"
                        + (f" · {weak_n} below 80%" if weak_n else ""),
            "rows": grades,
            "y_max": 100,
            "threshold": 90,
        })

    # ── Chart 2: concept coverage ───────────────────────────────────────
    concepts: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (k:LMSConcept {student_email: $email})
            WHERE k.course_lms_id = $cid
            OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
            WITH k, count(DISTINCT r) AS breadth
            RETURN k.name, coalesce(k.mention_count, 0) AS mc, breadth
            ORDER BY (coalesce(k.mention_count, 0) + breadth) DESC
            LIMIT 12
            """,
            {"email": student_email, "cid": course_lms_id},
        )
        for row in res.result_set:
            name, mc, breadth = row
            if not name:
                continue
            concepts.append({
                "label": (name or "").strip()[:22],
                "value": int(mc or 0),
                "x": int(breadth or 0),
            })
    except Exception as e:
        logger.debug("course_charts.concepts: %s", e)
    if concepts:
        charts.append({
            "id": "concept-coverage",
            "type": "dots",
            "title": "// concept coverage",
            "subtitle": "x = resources mentioning it · y = total mentions",
            "rows": concepts,
        })

    # ── Chart 3: announcement timeline ──────────────────────────────────
    # Surfaced when the richer charts above (grades / concept coverage)
    # couldn't fill — e.g. announcement-only courses like ACE-UE 110 or
    # MPAMB sec 006 where the professor posts but no graded items yet
    # exist. Buckets announcements by week, plots count per week.
    if len(charts) < 2:
        try:
            from datetime import datetime, timezone
            from collections import OrderedDict
            res = graph.query(
                """
                MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
                WHERE an.posted_at IS NOT NULL
                RETURN an.posted_at ORDER BY an.posted_at ASC
                """,
                {"cid": course_lms_id},
            )
            posted_dates = []
            for row in res.result_set:
                p = row[0]
                if not p:
                    continue
                try:
                    posted_dates.append(datetime.fromisoformat(
                        str(p).replace("Z", "+00:00")
                    ).date())
                except Exception:
                    continue
            if posted_dates:
                # Bucket by Monday-of-iso-week label "mm.dd"
                from datetime import timedelta
                def _week_key(d):
                    mon = d - timedelta(days=d.weekday())
                    return mon
                bucket: dict = OrderedDict()
                first_mon = _week_key(posted_dates[0])
                last_mon = _week_key(posted_dates[-1])
                cur = first_mon
                while cur <= last_mon:
                    bucket[cur] = 0
                    cur = cur + timedelta(days=7)
                for d in posted_dates:
                    bucket[_week_key(d)] += 1
                rows = [
                    {"label": f"{k.month:02d}.{k.day:02d}",
                     "value": v}
                    for k, v in bucket.items()
                ]
                charts.append({
                    "id": "announcement-timeline",
                    "type": "bars",
                    "title": "// when the professor posts",
                    "subtitle": f"{len(posted_dates)} announcement"
                                + ("" if len(posted_dates) == 1 else "s")
                                + f" across {len(rows)} week"
                                + ("" if len(rows) == 1 else "s"),
                    "rows": rows,
                })
        except Exception as e:
            logger.debug("course_charts.announcement_timeline: %s", e)

    # ── Chart 4 (last resort): per-type inventory ────────────────────────
    # If we still have nothing — module-shell-only courses like MPAMB sec
    # 001 — surface what little is there so the strip isn't empty.
    if len(charts) == 0:
        try:
            res = graph.query(
                """
                MATCH (c:LMSCourse {lms_id: $cid})
                OPTIONAL MATCH (c)-[:HAS_MODULE]->(m)
                OPTIONAL MATCH (m)-[:HAS_ITEM]->(r:LMSResource)
                OPTIONAL MATCH (c)-[:HAS_ANNOUNCEMENT]->(an)
                OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a)
                OPTIONAL MATCH (c)-[:HAS_GRADE]->(g)
                OPTIONAL MATCH (c)-[:HAS_DISCUSSION]->(d)
                OPTIONAL MATCH (c)-[:HAS_QUIZ]->(q)
                RETURN count(DISTINCT m), count(DISTINCT r), count(DISTINCT an),
                       count(DISTINCT a), count(DISTINCT g), count(DISTINCT d),
                       count(DISTINCT q)
                """,
                {"cid": course_lms_id},
            )
            if res.result_set:
                mm, rr, an, ass, gr, di, qz = res.result_set[0]
                rows = [
                    ("modules", mm), ("items", rr), ("announce", an),
                    ("assigns", ass), ("grades", gr),
                    ("discuss", di), ("quizzes", qz),
                ]
                rows = [{"label": k, "value": int(v or 0)} for k, v in rows]
                # Always include the chart — empty bars communicate "the
                # crawler ran but the LMS exposes nothing" honestly.
                charts.append({
                    "id": "course-inventory",
                    "type": "bars",
                    "title": "// what we've ingested",
                    "subtitle": "everything we know about this course, by type",
                    "rows": rows,
                })
        except Exception as e:
            logger.debug("course_charts.inventory: %s", e)

    return charts


def concept_charts(*, student_email: str, concept_key: str) -> list[dict[str, Any]]:
    """Two charts for a concept-detail panel:
       1. resource breadth — which materials mention this concept, by chunks
       2. grade signal — graded items whose name contains the concept seed"""
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []

    # ── Chart 1: resource breadth ───────────────────────────────────────
    resources: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, count(ch) AS chunks
            RETURN r.title, chunks,
                   coalesce(r.material_kind, r.kind, '') AS kind
            ORDER BY chunks DESC LIMIT 8
            """,
            {"email": student_email, "nk": concept_key},
        )
        for row in res.result_set:
            title, chunks, _kind = row
            if not title:
                continue
            resources.append({
                "label": (title or "").strip()[:24],
                "value": int(chunks or 0),
            })
    except Exception as e:
        logger.debug("concept_charts.resources: %s", e)
    if resources:
        total_chunks = sum(r["value"] for r in resources)
        charts.append({
            "id": "resource-breadth",
            "type": "bars",
            "title": "// where this concept lives",
            "subtitle": f"{total_chunks} indexed chunks across {len(resources)} materials",
            "rows": resources,
        })

    # ── Chart 2: grade signal ────────────────────────────────────────────
    grades: list[dict] = []
    try:
        # Need concept's seed word + course context first.
        cinfo = graph.query(
            """
            MATCH (k:LMSConcept {student_email: $email, name_key: $nk})
            RETURN k.name, k.course_lms_id LIMIT 1
            """,
            {"email": student_email, "nk": concept_key},
        )
        if cinfo.result_set:
            name, course_lms_id = cinfo.result_set[0]
            seed = (name or "").split()[0] if name else ""
            if seed and course_lms_id:
                res = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                    RETURN g.item_name, g.points_earned, g.points_possible
                    ORDER BY g.last_crawled_at DESC LIMIT 8
                    """,
                    {"cid": course_lms_id, "seed": seed},
                )
                for row in res.result_set:
                    item, pe, pp = row
                    pct = _safe_pct(pe, pp)
                    if pct is None:
                        continue
                    grades.append({
                        "label": (item or "").strip()[:22],
                        "value": pct,
                        "weak": pct < 80,
                    })
    except Exception as e:
        logger.debug("concept_charts.grades: %s", e)
    if grades:
        grades.reverse()
        weak_n = sum(1 for r in grades if r["weak"])
        charts.append({
            "id": "concept-grade-signal",
            "type": "bars",
            "title": "// grade signal for this concept",
            "subtitle": (f"{weak_n} weak score{'' if weak_n == 1 else 's'} "
                         f"out of {len(grades)} items matching the concept seed"),
            "rows": grades,
            "y_max": 100,
            "threshold": 90,
        })

    return charts


def today_charts(*, student_email: str) -> list[dict[str, Any]]:
    """One chart for the today panel: deadline density across the next 14 days."""
    from datetime import datetime, timedelta, timezone
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []
    try:
        today = datetime.now(timezone.utc).date()
        end = today + timedelta(days=14)
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date >= $start AND a.due_date < $end
            RETURN a.due_date, c.code
            """,
            {"start": today.isoformat(), "end": end.isoformat()},
        )
        counts: dict[str, int] = {}
        for row in res.result_set:
            due, _code = row
            try:
                d = datetime.fromisoformat(str(due).replace("Z", "+00:00")).date()
            except Exception:
                continue
            key = d.isoformat()
            counts[key] = counts.get(key, 0) + 1
        rows = []
        for i in range(14):
            d = today + timedelta(days=i)
            label = d.strftime("%a").lower()
            rows.append({"label": label, "value": counts.get(d.isoformat(), 0)})
        if any(r["value"] > 0 for r in rows):
            charts.append({
                "id": "deadline-density",
                "type": "bars",
                "title": "// deadlines · next 14 days",
                "subtitle": f"{sum(counts.values())} due in the next two weeks",
                "rows": rows,
            })
    except Exception as e:
        logger.debug("today_charts: %s", e)
    return charts
