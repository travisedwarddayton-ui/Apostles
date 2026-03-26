"""Cypher queries for traversing the student academic DAG."""

from app.neo4j_driver import get_neo4j


def get_student_dag(student_id: str) -> dict:
    """Get the full DAG for a student: all nodes and edges."""
    driver = get_neo4j()
    with driver.session() as session:
        # Get all nodes connected to this student
        result = session.run(
            """
            MATCH (s:Student {id: $sid})-[r1]->(n)
            OPTIONAL MATCH (n)-[r2]->(m)
            WHERE m.student_id = $sid OR m IS NULL
            RETURN
                collect(DISTINCT {
                    id: elementId(n),
                    labels: labels(n),
                    props: properties(n)
                }) AS nodes,
                collect(DISTINCT {
                    id: elementId(r1),
                    type: type(r1),
                    source: elementId(startNode(r1)),
                    target: elementId(endNode(r1))
                }) + collect(DISTINCT {
                    id: elementId(r2),
                    type: type(r2),
                    source: elementId(startNode(r2)),
                    target: elementId(endNode(r2))
                }) AS edges
            """,
            sid=student_id,
        )
        record = result.single()
        if not record:
            return {"nodes": [], "edges": []}
        return {
            "nodes": record["nodes"],
            "edges": [e for e in record["edges"] if e["id"] is not None],
        }


def get_critical_path(student_id: str) -> list[dict]:
    """Find the longest dependency chain with the soonest deadline.

    Returns ordered list of nodes on the critical path.
    """
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH path = (a:Assignment {student_id: $sid})-[:DUE_BEFORE|DEPENDS_ON*]->(end_node)
            WHERE NOT (end_node)-[:DUE_BEFORE|DEPENDS_ON]->()
            WITH path, length(path) AS pathLen,
                 CASE
                   WHEN end_node:Exam THEN end_node.date
                   WHEN end_node:Assignment THEN end_node.due_date
                 END AS deadline
            ORDER BY pathLen DESC, deadline ASC
            LIMIT 1
            UNWIND nodes(path) AS n
            RETURN {
                labels: labels(n),
                title: n.title,
                date: COALESCE(n.due_date, n.date),
                code: n.code
            } AS node
            """,
            sid=student_id,
        )
        return [record["node"] for record in result]


def get_conflicts(student_id: str) -> list[dict]:
    """Find overlapping time blocks (class sessions, events, exams)."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (n1 {student_id: $sid}), (n2 {student_id: $sid})
            WHERE (n1:ClassSession OR n1:CalendarEvent OR n1:Exam)
              AND (n2:ClassSession OR n2:CalendarEvent OR n2:Exam)
              AND elementId(n1) < elementId(n2)
              AND n1.start IS NOT NULL AND n2.start IS NOT NULL
              AND n1.end IS NOT NULL AND n2.end IS NOT NULL
              AND n1.start < n2.end AND n2.start < n1.end
            RETURN {
                item1: {labels: labels(n1), title: n1.title, start: n1.start, end: n1.end},
                item2: {labels: labels(n2), title: n2.title, start: n2.start, end: n2.end}
            } AS conflict
            """,
            sid=student_id,
        )
        return [record["conflict"] for record in result]


def get_upcoming_deadlines(student_id: str, days: int = 7) -> list[dict]:
    """Get assignments and exams due within N days, ordered by urgency."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (c:Course {student_id: $sid})-[:HAS_ASSIGNMENT|HAS_EXAM]->(item)
            WHERE item.student_id = $sid
              AND (item.due_date IS NOT NULL OR item.date IS NOT NULL)
              AND date(COALESCE(item.due_date, item.date)) <= date() + duration({days: $days})
              AND date(COALESCE(item.due_date, item.date)) >= date()
            RETURN {
                type: CASE WHEN item:Assignment THEN 'assignment' ELSE 'exam' END,
                title: item.title,
                date: COALESCE(item.due_date, item.date),
                course: c.code
            } AS item
            ORDER BY COALESCE(item.due_date, item.date) ASC
            """,
            sid=student_id,
            days=days,
        )
        return [record["item"] for record in result]


def get_courses(student_id: str) -> list[dict]:
    """Get all courses for a student with counts of assignments and exams."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {id: $sid})-[:ENROLLED_IN]->(c:Course)
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:Assignment)
            OPTIONAL MATCH (c)-[:HAS_EXAM]->(e:Exam)
            OPTIONAL MATCH (c)-[:HAS_SESSION]->(cs:ClassSession)
            RETURN {
                code: c.code,
                name: c.name,
                assignments: count(DISTINCT a),
                exams: count(DISTINCT e),
                sessions: count(DISTINCT cs)
            } AS course
            ORDER BY c.code
            """,
            sid=student_id,
        )
        return [record["course"] for record in result]
