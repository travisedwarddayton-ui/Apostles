'''MongoDB-backed store for students, universities, and sync state.

Replaces PostgreSQL — MongoDB is the single source of truth for student registry.
'''

from datetime import datetime, timezone

from app.mongo_driver import get_students_collection
from app.neo4j_driver import get_student_graph, initialize_student_graph


async def upsert_student(
    email: str,
    name: str,
    domain: str,
    provider: str,
    access_token: str,
    refresh_token: str | None,
    token_expires_at: str,
) -> dict:
    """Create or update a student + university in MongoDB. Returns student dict."""
    # Update student in MongoDB
    collection = get_students_collection()
    now = datetime.now(timezone.utc)
    await collection.update_one(
        {'email': email},
        {
            '$set': {
                'email': email,
                'name': name,
                'domain': domain,
                'provider': provider,
                'access_token': access_token,
                'refresh_token': refresh_token,
                'token_expires_at': token_expires_at,
            },
            '$setOnInsert': {'created_at': now}
        },
        upsert=True
    )
    
    # Create/update Student node in FalkorDB graph
    graph = get_student_graph(email)
    # Idempotent per-student graph init (vector indexes).
    initialize_student_graph(email)
    graph.query(
        'MERGE (s:Student {email: $email}) ON CREATE SET s.created_at = $now SET s.name = $name',
        {'email': email, 'name': name, 'now': now.isoformat()}
    )
    
    return {
        'email': email,
        'name': name,
        'id': email,  # Placeholder - will be updated to actual ID if needed
        'domain': domain,
        'provider': provider
    }


async def get_student_by_email(email: str) -> dict | None:
    """Fetch a student by email from MongoDB."""
    doc = await get_students_collection().find_one({'email': email})
    return doc


async def update_sync_status(email: str, status: str):
    """Update sync status on a student document in MongoDB."""
    await get_students_collection().update_one(
        {'email': email},
        {
            '$set': {
                'sync_status': status,
                'last_sync_at': datetime.now(timezone.utc)
            }
        }
    )


async def detect_provider_for_domain(domain: str) -> str | None:
    """Check if we already know a domain's provider from MongoDB."""
    doc = await get_students_collection().find_one({'domain': domain})
    return doc.get('provider') if doc else None