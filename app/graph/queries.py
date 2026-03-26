"""Cypher queries for the semantic knowledge graph.

Uses Neo4j vector indexes for semantic similarity search.
"""

from app.neo4j_driver import get_neo4j
from app.graph.embedder import embed_text


def semantic_search(email: str, query: str, limit: int = 10) -> list[dict]:
    """Search emails by meaning using vector similarity."""
    query_embedding = embed_text(query)
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            CALL db.index.vector.queryNodes('email_embeddings', $limit, $embedding)
            YIELD node, score
            WHERE node.student_email = $email
            RETURN node.subject AS subject, node.from_addr AS from_addr,
                   node.snippet AS snippet, node.date AS date, score
            ORDER BY score DESC
            """,
            email=email,
            embedding=query_embedding,
            limit=limit,
        )
        return [record.data() for record in result]


def find_similar_emails(email: str, subject: str, limit: int = 5) -> list[dict]:
    """Find emails semantically similar to a given email."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (et:EmailThread {subject: $subject, student_email: $email})
            WHERE et.embedding IS NOT NULL
            CALL db.index.vector.queryNodes('email_embeddings', $limit + 1, et.embedding)
            YIELD node, score
            WHERE node <> et AND node.student_email = $email
            RETURN node.subject AS subject, node.from_addr AS from_addr,
                   node.snippet AS snippet, score
            ORDER BY score DESC
            LIMIT $limit
            """,
            email=email,
            subject=subject,
            limit=limit,
        )
        return [record.data() for record in result]


def get_student_dag(email: str) -> dict:
    """Get the full knowledge graph for a student."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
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
            """,
            email=email,
        )
        record = result.single()
        if not record:
            return {"nodes": [], "edges": []}
        return {
            "nodes": [n for n in record["nodes"] if n["id"] is not None],
            "edges": [e for e in record["edges"] if e.get("source") is not None],
        }


def get_graph_stats(email: str) -> dict:
    """Get summary stats of the knowledge graph."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})
            OPTIONAL MATCH (s)-[:HAS_EMAIL]->(et:EmailThread)
            OPTIONAL MATCH (s)-[:HAS_EVENT]->(ev:CalendarEvent)
            OPTIONAL MATCH (c:Contact)-[:SENT]->(et)
            WITH count(DISTINCT et) AS emails,
                 count(DISTINCT ev) AS events,
                 count(DISTINCT c) AS contacts
            RETURN emails, events, contacts
            """,
            email=email,
        )
        record = result.single()
        return record.data() if record else {}


def get_top_contacts(email: str, limit: int = 10) -> list[dict]:
    """Get most frequent contacts."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (c:Contact)-[:SENT]->(et:EmailThread)<-[:HAS_EMAIL]-(s:Student {email: $email})
            WITH c, count(et) AS emails_sent
            RETURN c.email AS contact, c.domain AS domain, emails_sent
            ORDER BY emails_sent DESC
            LIMIT $limit
            """,
            email=email,
            limit=limit,
        )
        return [record.data() for record in result]


def get_courses(email: str) -> list[dict]:
    """Get courses (if any academic entities detected)."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:Course)
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:Assignment)
            OPTIONAL MATCH (c)-[:HAS_EXAM]->(e:Exam)
            WITH c, count(DISTINCT a) AS assignments, count(DISTINCT e) AS exams
            RETURN {
                code: c.code, name: c.name,
                assignments: assignments, exams: exams
            } AS course
            ORDER BY c.code
            """,
            email=email,
        )
        return [record["course"] for record in result]


def get_upcoming_deadlines(email: str, days: int = 7) -> list[dict]:
    """Get upcoming calendar events."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
            WHERE ev.start IS NOT NULL
            RETURN {title: ev.title, start: ev.start, end: ev.end, location: ev.location} AS event
            ORDER BY ev.start ASC
            LIMIT 20
            """,
            email=email,
        )
        return [record["event"] for record in result]
