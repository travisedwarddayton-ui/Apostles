"""Cypher queries for the semantic knowledge graph.

Uses FalkorDB vector indexes for semantic similarity search.
"""

import logging

from app.neo4j_driver import get_student_graph
from app.graph.embedder import embed_text
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)


def semantic_search(email: str, query: str, limit: int = 10) -> list[dict]:
    """Search emails by meaning using vector similarity."""
    query_embedding = embed_text(query)
    graph = get_student_graph(email)
    result = graph.query("""
        CALL db.idx.vector.queryNodes('EmailThread', 'embedding', $limit, $embedding)
        YIELD node, score
        WHERE node.student_email = $email
        RETURN node.subject AS subject, node.from_addr AS from_addr,
               node.snippet AS snippet, node.date AS date, score
        ORDER BY score DESC
        """, {"email": email, "embedding": query_embedding, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def find_similar_emails(email: str, subject: str, limit: int = 5) -> list[dict]:
    """Find emails semantically similar to a given email."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (et:EmailThread {subject: $subject, student_email: $email})
        WHERE et.embedding IS NOT NULL
        CALL db.idx.vector.queryNodes('EmailThread', 'embedding', $limit + 1, et.embedding)
        YIELD node, score
        WHERE node <> et AND node.student_email = $email
        RETURN node.subject AS subject, node.from_addr AS from_addr,
               node.snippet AS snippet, score
        ORDER BY score DESC
        LIMIT $limit
        """, {"email": email, "subject": subject, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_student_dag(email: str) -> dict:
    """Get the full knowledge graph for a student."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[r1]->(n)
        OPTIONAL MATCH (n)<-[r2]-(m)
        WHERE m <> s
        WITH collect(DISTINCT {
                id: elementId(n),
                labels: labels(n),
                props: {
                    subject: n.subject, title: n.title, name: n.name,
                    email: n.email, domain: n.domain, from_addr: n.from_addr,
                    snippet: n.snippet, start: n.start, location: n.location
                }
            }) AS nodes1,
            collect(DISTINCT {
                id: elementId(m),
                labels: labels(m),
                props: {name: m.name, email: m.email, domain: m.domain}
            }) AS nodes2,
            collect(DISTINCT {
                type: type(r1),
                source: elementId(startNode(r1)),
                target: elementId(endNode(r1))
            }) AS edges1,
            collect(DISTINCT {
                type: type(r2),
                source: elementId(startNode(r2)),
                target: elementId(endNode(r2))
            }) AS edges2
        RETURN nodes1 + nodes2 AS nodes, edges1 + edges2 AS edges
        """, {"email": email})
    record = first_dict(result)
    if not record:
        return {"nodes": [], "edges": []}
    return {
        "nodes": [n for n in record[0] if n["id"] is not None],
        "edges": [e for e in record[1] if e.get("source") is not None],
    }


def get_graph_stats(email: str) -> dict:
    """Get summary stats of the knowledge graph."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})
        OPTIONAL MATCH (s)-[:HAS_EMAIL]->(et:EmailThread)
        OPTIONAL MATCH (s)-[:HAS_EVENT]->(ev:CalendarEvent)
        OPTIONAL MATCH (c:Contact)-[:SENT]->(et)
        WITH count(DISTINCT et) AS emails,
             count(DISTINCT ev) AS events,
             count(DISTINCT c) AS contacts
        RETURN emails, events, contacts
        """, {"email": email})
    # first_dict already returns a {header: value} dict; the old code was
    # zipping headers against the dict (which iterates its keys), producing
    # {emails: "emails", events: "events", contacts: "contacts"}.
    return first_dict(result) or {}


def get_top_contacts(email: str, limit: int = 10) -> list[dict]:
    """Get most frequent contacts."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (c:Contact)-[:SENT]->(et:EmailThread)<-[:HAS_EMAIL]-(s:Student {email: $email})
        WITH c, count(et) AS emails_sent
        RETURN c.email AS contact, c.domain AS domain, emails_sent
        ORDER BY emails_sent DESC
        LIMIT $limit
        """, {"email": email, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_courses(email: str) -> list[dict]:
    """Get courses populated by the CourseAgent LangGraph.

    Reads :LMSCourse (and counts :LMSAssignment children) — the labels
    written by agents/src/course-graph. The legacy :Course / :Assignment
    labels are not written by the current sync path.
    """
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        WITH c, count(DISTINCT a) AS assignments, count(DISTINCT m) AS modules
        RETURN {
            lms_id: c.lms_id, code: c.code, name: c.title,
            assignments: assignments, exams: 0, modules: modules
        } AS course
        ORDER BY c.code
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_assignments(email: str) -> list[dict]:
    """Every LMS assignment for the student with its parent course, flat dicts
    ({lms_id, title, due_date, course, course_code}). Assignments with no parent
    course come back with course=None (grouped under "Other" by the caller).
    Source of truth for the server-rendered /assignments page."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})
        OPTIONAL MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a)
        RETURN a.lms_id AS lms_id, a.title AS title, a.due_date AS due_date,
               c.title AS course, c.code AS course_code
        ORDER BY a.due_date ASC
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_upcoming_deadlines(email: str, days: int = 7) -> list[dict]:
    """Get upcoming calendar events."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start IS NOT NULL
        RETURN {title: ev.title, start: ev.start, end: ev.end, location: ev.location} AS event
        ORDER BY ev.start ASC
        LIMIT 20
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_calendar_events(email: str) -> list[dict]:
    """All calendar events as FLAT dicts ({title, start, end, location}), ascending.

    Unlike get_upcoming_deadlines() — which wraps each row under an 'event' key
    (RETURN {...} AS event) and caps at the EARLIEST 20 events regardless of date —
    this returns flat per-column rows so the caller can window/bucket by parsed date
    (past-due vs today vs this-week) without an envelope or a stale 20-row cap.
    """
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start IS NOT NULL
        RETURN ev.title AS title, ev.start AS start, ev.end AS end, ev.location AS location
        ORDER BY ev.start ASC
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


# Words that mark a syllabus event / generic item as a hard deadline rather
# than a routine class meeting. Kept here (not in the route) so every surface
# classifies consistently.
_DEADLINE_WORDS = (
    "due", "deadline", "quiz", "exam", "midterm", "final", "test",
    "submit", "assignment", "paper", "project", "presentation", "homework",
)


def get_calendar_week_items(email: str) -> list[dict]:
    """Every DATED item a student calendar should show, as flat dicts:
    {title, start, end, location, course, kind, amount}.

    Unions the real academic spine — LMSAssignment.due_date and
    SyllabusEvent.date — with Google CalendarEvent and any golden-record
    Deadline / FinancialEvent / ActionItem. ``get_calendar_events`` alone only
    returns CalendarEvent, which is empty for most students; this is the source
    of truth for the weekly /calendar view, which windows/buckets by parsed date.

    Each source is queried independently and defensively: a missing label or
    property degrades that one source to nothing rather than breaking the page.
    ``kind`` is one of "deadline" | "study" | "event".
    """
    graph = get_student_graph(email)
    items: list[dict] = []

    def _run(cypher: str, build):
        try:
            res = graph.query(cypher, {"email": email})
        except Exception as e:
            logger.debug(f"calendar week source skipped: {e}")
            return
        for row in res.result_set:
            try:
                it = build(dict(zip([h[1] for h in res.header], row)))
            except Exception:
                continue
            if it and it.get("start"):
                items.append(it)

    def _kind(*texts) -> str:
        blob = " ".join(t for t in texts if t).lower()
        return "deadline" if any(w in blob for w in _DEADLINE_WORDS) else "study"

    # Google Calendar events
    _run(
        """
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start IS NOT NULL
        RETURN ev.title AS title, ev.start AS start, ev.end AS end, ev.location AS location
        """,
        lambda r: {"title": (r.get("title") or "Untitled"), "start": r.get("start"),
                   "end": r.get("end"), "location": r.get("location") or "",
                   "course": "", "kind": "event", "amount": None},
    )

    # LMS assignments — the due date IS the deadline
    _run(
        """
        MATCH (a:LMSAssignment {student_email: $email})
        WHERE a.due_date IS NOT NULL AND a.due_date <> ''
        RETURN a.title AS title, a.due_date AS start, a.course_name AS course
        """,
        lambda r: {"title": (r.get("title") or "Assignment"), "start": r.get("start"),
                   "end": None, "location": "", "course": r.get("course") or "",
                   "kind": "deadline", "amount": None},
    )

    # Syllabus events — class meetings, exams, due dates extracted from syllabi
    _run(
        """
        MATCH (e:SyllabusEvent {student_email: $email})
        WHERE e.date IS NOT NULL AND e.date <> ''
        RETURN e.title AS title, e.date AS start, e.kind AS skind, e.course_code AS course
        """,
        lambda r: {"title": (r.get("title") or "Class"), "start": r.get("start"),
                   "end": None, "location": "", "course": r.get("course") or "",
                   "kind": _kind(r.get("title"), r.get("skind")), "amount": None},
    )

    # Golden-record deadlines / financial / action items (present once email
    # mining has run; absent for portal-only students — hence defensive).
    _run(
        """
        MATCH (d:Deadline {student_email: $email})
        WHERE d.status = 'active' AND d.due_date IS NOT NULL AND d.due_date <> ''
        RETURN DISTINCT d.title AS title, d.due_date AS start, d.course_code AS course
        """,
        lambda r: {"title": (r.get("title") or "Deadline"), "start": r.get("start"),
                   "end": None, "location": "", "course": r.get("course") or "",
                   "kind": "deadline", "amount": None},
    )
    _run(
        """
        MATCH (f:FinancialEvent {student_email: $email})
        WHERE f.status = 'active' AND f.due_date IS NOT NULL AND f.due_date <> ''
        RETURN DISTINCT f.title AS title, f.due_date AS start, f.amount AS amount
        """,
        lambda r: {"title": (r.get("title") or "Payment"), "start": r.get("start"),
                   "end": None, "location": "", "course": "",
                   "kind": "deadline", "amount": r.get("amount")},
    )
    _run(
        """
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.status = 'active' AND a.due_date IS NOT NULL AND a.due_date <> ''
        RETURN DISTINCT a.description AS title, a.due_date AS start
        """,
        lambda r: {"title": (r.get("title") or "To do"), "start": r.get("start"),
                   "end": None, "location": "", "course": "",
                   "kind": "deadline", "amount": None},
    )

    # Collapse duplicates the same way the old week view did: the same titled
    # item on the same day (across sources / repeated syllabus rows) is one item.
    # A "deadline" wins over a "study" tag for the same key.
    deduped: dict[tuple, dict] = {}
    for it in items:
        key = ((it.get("title") or "").strip().lower(), str(it.get("start"))[:10])
        prev = deduped.get(key)
        if prev is None:
            deduped[key] = it
        elif it["kind"] == "deadline" and prev["kind"] != "deadline":
            deduped[key] = it
    return list(deduped.values())
