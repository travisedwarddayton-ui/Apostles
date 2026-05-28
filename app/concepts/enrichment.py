"""Shared concept-enrichment helpers.

Pulled out so today_graph, concept_deepdive_graph, and any future
surface that needs to surround a concept with grades + resources +
related concepts produce IDENTICAL data shapes. One scoring rule,
one ranking rule, one weakness heuristic.

The functions are async helpers (not LangGraph nodes themselves) so
each thread's graph can wire them into the right edge — concept does
this AFTER load_concept, today does it AFTER pick_headline — without
duplicating Cypher.
"""

from __future__ import annotations

import logging
from typing import Any

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


# Material kind priority — same ordering used by today's enrichment.
# Lower = surfaced first. Forward-compatible: unknown kinds bucket
# alongside "" / None so a brand-new material_kind value lands at the
# end rather than silently disappearing.
_KIND_RANK = {
    "syllabus": 0, "lecture": 1, "reading": 2,
    "assignment": 3, "reference": 4, "exam": 5,
    "other": 6, "": 7, None: 7,
}


async def grade_signals_for_concept(*, student_email: str,
                                    concept_name: str,
                                    course_lms_id: str | None,
                                    limit: int = 6) -> list[dict]:
    """Graded items whose item_name contains the concept's seed token —
    same heuristic the weakness flag uses, returned with actual pct +
    gap_to_mastery so the UI can render pills with the right colour
    affordance.

    Returns [] if either input is missing or the course has no grades.
    """
    if not concept_name or not course_lms_id:
        return []
    seed = (concept_name or "").split()[0]
    if not seed:
        return []
    graph = get_student_graph(student_email)
    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
            ORDER BY g.last_crawled_at DESC LIMIT $lim
            """,
            {"cid": course_lms_id, "seed": seed, "lim": int(limit)},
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
        logger.debug("grade_signals_for_concept(%s): %s", concept_name, e)
    return out


async def learning_resources_for_concept(*, student_email: str,
                                         concept_key: str,
                                         limit: int = 5) -> list[dict]:
    """LMSResources MENTIONING the concept, ranked by kind priority
    then chunk_count. Each row carries a `thread_id` so the dashboard
    can route via the existing data-th-jump delegate without extra wiring.
    """
    if not concept_key:
        return []
    graph = get_student_graph(student_email)
    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, count(ch) AS chunks
            RETURN coalesce(r.resource_id, r.id) AS rid,
                   r.title, r.url,
                   coalesce(r.material_kind, r.kind) AS kind,
                   chunks
            """,
            {"email": student_email, "nk": concept_key},
        )
        for row in res.result_set:
            rid, title, url, kind, chunks = row
            if not rid:
                continue
            rows.append({
                "resource_id": rid,
                "title": title or "(untitled material)",
                "url": url,
                "kind": (kind or "").lower(),
                "chunk_count": int(chunks or 0),
                "thread_id": f"syllabus-{rid}",
            })
    except Exception as e:
        logger.debug("learning_resources_for_concept(%s): %s", concept_key, e)
    rows.sort(key=lambda r: (_KIND_RANK.get(r["kind"], 7), -r["chunk_count"]))
    return rows[:limit]


async def related_concepts_of(*, student_email: str,
                              concept_key: str,
                              limit: int = 3) -> list[dict]:
    """Concepts that co-MENTION the same resources as `concept_key`.
    `cluster_strength` = count of shared MENTIONING resources. Each
    row carries a `weak` flag for the dashboard's red affordance and
    a `thread_id` so chip clicks route to the concept thread.
    """
    if not concept_key:
        return []
    graph = get_student_graph(student_email)
    out: list[dict] = []
    try:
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
            {"email": student_email, "nk": concept_key},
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
        logger.debug("related_concepts_of(%s): %s", concept_key, e)
    return out[:limit]
