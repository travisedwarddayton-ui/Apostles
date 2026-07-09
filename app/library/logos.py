"""Logos (Faithlife) library connection — state + graph reads.

Fail-closed, no fabricated data. A student has a Logos connection ONLY once a
real credential/session has been stored (via app/api/library.py); until then
``get_connection`` returns None and the Library page shows the "not connected"
state. ``read_library_resources`` returns only resources actually projected
into the student's own FalkorDB graph by ``app/sync/logos_library_graph.py``.

What we store vs. what we DON'T
-------------------------------
We hold, per student: the connection record (account label + opaque session
material + last-sync marker) in Mongo, and, in the student graph, one
``:Resource {source:'logos'}`` node per owned book — TITLE / AUTHOR / TYPE /
Logos deep-link only. We deliberately do NOT ingest the licensed full text of
a book: Logos resources are licensed to the individual reader, not to us for
redistribution or embedding. Barnabas cites the book and links the student
into Logos to read it.
"""
from __future__ import annotations

from typing import Any

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph

_CONNECTIONS = "logos_connections"     # dio.logos_connections, _id = student email


async def get_connection(email: str) -> dict[str, Any] | None:
    """The student's Logos connection record, or None if not connected.

    Never returns a placeholder — bool(get_connection(...)) is the single
    source of truth for the 'connected' state.
    """
    doc = await get_db()[_CONNECTIONS].find_one({"_id": email, "status": "connected"})
    if not doc:
        return None
    return {
        "account_label": doc.get("account_label"),
        "last_synced": doc.get("last_synced"),
        "resource_count": doc.get("resource_count", 0),
    }


async def save_connection(email: str, *, account_label: str | None,
                          session: dict[str, Any]) -> None:
    """Persist a real, verified Logos connection. ``session`` holds the opaque
    auth material the sync graph replays (OAuth token or headless session)."""
    await get_db()[_CONNECTIONS].update_one(
        {"_id": email},
        {"$set": {"status": "connected", "account_label": account_label,
                  "session": session}},
        upsert=True,
    )


async def mark_synced(email: str, *, resource_count: int, when: str) -> None:
    await get_db()[_CONNECTIONS].update_one(
        {"_id": email},
        {"$set": {"last_synced": when, "resource_count": resource_count}},
    )


async def disconnect(email: str) -> None:
    """Remove the connection AND the student's projected Logos resources.
    Formation data is sacred — disconnect fully removes what we pulled."""
    await get_db()[_CONNECTIONS].delete_one({"_id": email})
    try:
        get_student_graph(email).query(
            "MATCH (r:Resource {student_email:$email, source:'logos'}) "
            "OPTIONAL MATCH (r)-[:HAS_CHUNK]->(k:LMSChunk) "
            "DETACH DELETE r, k",
            {"email": email},
        )
    except Exception:
        pass


def read_library_resources(email: str) -> list[dict[str, Any]]:
    """Logos resources projected into the student graph (sync FalkorDB read).

    Returns [] when nothing has been synced — the page shows the empty state,
    never sample rows.
    """
    try:
        res = get_student_graph(email).query(
            "MATCH (r:Resource {student_email:$email, source:'logos'}) "
            "RETURN coalesce(r.title,'Untitled') AS title, "
            "       coalesce(r.author,'') AS author, "
            "       coalesce(r.resource_type,'') AS type, "
            "       coalesce(r.tradition,'') AS tradition, "
            "       coalesce(r.url,'') AS url "
            "ORDER BY toLower(coalesce(r.author,'')), toLower(title)",
            {"email": email},
        )
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for title, author, rtype, tradition, url in res.result_set:
        out.append({"title": title, "author": author or None,
                    "type": rtype or None, "tradition": tradition or None,
                    "url": url or None})
    return out
