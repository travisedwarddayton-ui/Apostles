"""Link assignment instruction-PDFs to their gradable assignment.

Course-content PDFs (`LMSResource`, `material_kind='assignment'`) and gradebook
items (`LMSAssignment`) are distinct nodes with different id namespaces and, in
real graphs, *no edge between them* (0 `HAS_RESOURCE` edges observed). Without
the link, clicking an "assignment" material tile cannot reach the homework
writing workspace — which is keyed on `LMSAssignment.lms_id` — so the SPA falls
back to the material viewer ('syllabus' view). See
`docs/adr-assignment-resource-link.md`.

This sweep populates `(:LMSAssignment)-[:HAS_RESOURCE]->(:LMSResource)` for
**confident** title matches, scoped per course. It is idempotent and additive
(MERGE only, never deletes), so it is safe to re-run as a sync node or by hand.

Matching is general — no hardcoded titles. We normalize titles to tokens
(reusing the citation engine's tokenizer), drop generic noise words, and score
by token overlap. A link is committed only when the best candidate clears
`THRESH` *and* the cluster of near-best candidates collapses to a single
distinct assignment title (duplicate gradebook rows of the same assignment are
tie-broken deterministically). Two *different* assignment titles tied at the top
is genuine ambiguity → skip (the tile then falls back to the viewer).
"""

from __future__ import annotations

import logging
from collections import defaultdict

from app.neo4j_driver import get_student_graph
from app.homework.cite_resolver import _title_tokens

logger = logging.getLogger(__name__)

# Tokens that carry no disambiguating signal between an instruction PDF and its
# gradebook assignment (filenames say "assignment"/"copy"/"pdf"; both sides say
# "paper"/"final"/"project"). Dropping them prevents generic-word false matches.
_NOISE = {
    "the", "a", "an", "of", "and", "for", "to", "in", "on", "with",
    "assignment", "assignments", "copy", "paper", "response", "final",
    "midterm", "project", "sheet", "report", "folder", "docx", "pdf",
    "draft", "instructions", "guidelines", "rubric", "fall", "spring",
}

THRESH = 0.6      # minimum token-overlap to consider a match at all
MARGIN = 0.15     # candidates within this of the best form the "top cluster"


def _norm(title: str) -> set[str]:
    return _title_tokens(title or "") - _NOISE


def _score(a: str, b: str) -> float:
    """Token-overlap normalized by the smaller set (containment-friendly: an
    instruction filename often adds words like a course code or '- Copy')."""
    A, B = _norm(a), _norm(b)
    if not A or not B:
        return 0.0
    return len(A & B) / max(1, min(len(A), len(B)))


def _best_assignment(res_title: str,
                     candidates: list[tuple[str, str]]) -> tuple[str | None, float, str]:
    """Pick the gradable assignment this instruction-PDF belongs to.

    candidates: list of (assignment_lms_id, assignment_title) for the course.
    Returns (assignment_lms_id | None, score, reason).
    """
    if not candidates:
        return None, 0.0, "no_candidates"
    scored = sorted(
        ((_score(res_title, at), aid, at) for aid, at in candidates),
        key=lambda t: (-t[0], str(t[1])),  # score desc, then stable by lms_id
    )
    best_score = scored[0][0]
    if best_score < THRESH:
        return None, best_score, "below_threshold"

    # Top cluster: everything within MARGIN of the best score.
    cluster = [(aid, at, sc) for sc, aid, at in scored if best_score - sc <= MARGIN]
    distinct_titles = {_frozen(at) for _, at, _ in cluster}
    if len(distinct_titles) > 1:
        # Two genuinely different assignments tie at the top — don't guess.
        return None, best_score, "ambiguous_distinct_titles"

    # Single assignment (possibly duplicated gradebook rows): tie-break to the
    # lowest lms_id deterministically.
    aid = min((c[0] for c in cluster), key=lambda x: (len(str(x)), str(x)))
    return aid, best_score, "linked"


def _frozen(title: str) -> frozenset[str]:
    return frozenset(_norm(title))


def link_assignment_resources(student_email: str,
                              course_lms_id: str | None = None,
                              dry_run: bool = False) -> dict:
    """Populate HAS_RESOURCE for confident assignment<->instruction-PDF pairs.

    When course_lms_id is given, scope to that one course (the sync-node path);
    otherwise sweep every course for the student.
    """
    graph = get_student_graph(student_email)

    # 1) assignment-kind instruction PDFs, with their course id (via the module
    #    item edge — LMSResource.course_lms_id is also set, but the edge is the
    #    ground truth used everywhere else).
    res_cypher = (
        "MATCH (c:LMSCourse {student_email:$email})-[:HAS_MODULE*1..3]->"
        "(:LMSModule)-[:HAS_ITEM]->(r:LMSResource) "
        "WHERE toLower(coalesce(r.material_kind, r.kind,'')) = 'assignment' "
    )
    if course_lms_id:
        res_cypher += "AND c.lms_id = $cid "
    res_cypher += "RETURN c.lms_id AS cid, coalesce(r.resource_id, r.id) AS rid, coalesce(r.title,'') AS title"
    params = {"email": student_email}
    if course_lms_id:
        params["cid"] = course_lms_id
    resources = graph.query(res_cypher, params).result_set

    # 2) candidate assignments grouped by course (association is via the edge;
    #    LMSAssignment.course_lms_id is null in real data).
    asg_cypher = (
        "MATCH (c:LMSCourse {student_email:$email})-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
    )
    if course_lms_id:
        asg_cypher += "WHERE c.lms_id = $cid "
    asg_cypher += "RETURN c.lms_id AS cid, coalesce(a.lms_id,'') AS aid, coalesce(a.title,'') AS title"
    by_course: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for cid, aid, title in graph.query(asg_cypher, params).result_set:
        if aid:
            by_course[cid].append((aid, title))

    stats = {"resources": len(resources), "linked": 0,
             "ambiguous": 0, "no_match": 0, "pairs": []}

    for cid, rid, rtitle in resources:
        aid, score, reason = _best_assignment(rtitle, by_course.get(cid, []))
        if reason == "linked" and aid:
            stats["linked"] += 1
            stats["pairs"].append({"course": cid, "resource_id": rid,
                                   "assignment_lms_id": aid, "score": round(score, 3)})
            if not dry_run:
                graph.query(
                    "MATCH (a:LMSAssignment {student_email:$email}) "
                    "WHERE coalesce(a.lms_id,'') = $aid "
                    "MATCH (r:LMSResource {student_email:$email}) "
                    "WHERE coalesce(r.resource_id, r.id) = $rid "
                    "MERGE (a)-[h:HAS_RESOURCE]->(r) "
                    "SET h.link_method = 'title_match', h.link_score = $score",
                    {"email": student_email, "aid": aid, "rid": rid, "score": float(score)},
                )
        elif reason == "ambiguous_distinct_titles":
            stats["ambiguous"] += 1
        else:
            stats["no_match"] += 1

    logger.info("[link-assignment-resources] %s course=%s -> linked=%d ambiguous=%d no_match=%d%s",
                student_email, course_lms_id or "ALL", stats["linked"],
                stats["ambiguous"], stats["no_match"], " (dry-run)" if dry_run else "")
    return stats
