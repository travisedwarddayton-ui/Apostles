"""Neo4j-backed store for students, universities, and sync state.

Replaces PostgreSQL — Neo4j is the single source of truth.
"""

from datetime import datetime, timezone

from app.neo4j_driver import get_neo4j


def upsert_student(
    email: str,
    name: str,
    domain: str,
    provider: str,
    access_token: str,
    refresh_token: str | None,
    token_expires_at: str,
) -> dict:
    """Create or update a student + university in Neo4j. Returns student dict."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MERGE (u:University {domain: $domain})
            ON CREATE SET u.provider = $provider
            MERGE (s:Student {email: $email})
            ON CREATE SET s.name = $name, s.created_at = datetime()
            SET s.name = $name,
                s.access_token = $access_token,
                s.refresh_token = $refresh_token,
                s.token_expires_at = $token_expires_at
            MERGE (s)-[:ATTENDS]->(u)
            RETURN s.email AS email, s.name AS name,
                   elementId(s) AS id, u.domain AS domain, u.provider AS provider
            """,
            email=email,
            name=name,
            domain=domain,
            provider=provider,
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires_at,
        )
        return result.single().data()


def get_student_by_email(email: str) -> dict | None:
    """Fetch a student by email."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})-[:ATTENDS]->(u:University)
            RETURN s.email AS email, s.name AS name, elementId(s) AS id,
                   s.access_token AS access_token, s.refresh_token AS refresh_token,
                   s.token_expires_at AS token_expires_at, s.last_sync_at AS last_sync_at,
                   s.sync_status AS sync_status,
                   u.domain AS domain, u.provider AS provider
            """,
            email=email,
        )
        record = result.single()
        return record.data() if record else None


def update_sync_status(email: str, status: str):
    """Update sync status on a student node."""
    driver = get_neo4j()
    with driver.session() as session:
        session.run(
            """
            MATCH (s:Student {email: $email})
            SET s.sync_status = $status,
                s.last_sync_at = datetime()
            """,
            email=email,
            status=status,
        )


def detect_provider_for_domain(domain: str) -> str | None:
    """Check if we already know a domain's provider from Neo4j."""
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            "MATCH (u:University {domain: $domain}) RETURN u.provider AS provider",
            domain=domain,
        )
        record = result.single()
        return record["provider"] if record else None
