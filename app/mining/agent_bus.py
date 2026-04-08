"""Agent Message Bus — lightweight pub/sub for inter-agent coordination.

Publishers (e.g., email_agent during mining) emit events.
Subscribers (e.g., calendar_agent, study_coach) react to them.

Stored in MongoDB collection `agent_events`. Worker processes events
in order during each cycle. Events older than 7 days are pruned.

Event types:
- items_extracted: email mining found new dated items
- items_scheduled: calendar agent placed items on the schedule
- alert_generated: alert engine created new alerts
- briefing_updated: briefing was regenerated
- topic_drift: GDS detected new topic emerging
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Any

from app.mongo import get_mongo_db

logger = logging.getLogger(__name__)


async def publish(student_email: str, event_type: str, source_agent: str,
                  payload: dict, target_agents: list[str] | None = None) -> str:
    """Publish an event to the bus.

    Returns the event ID.
    """
    db = get_mongo_db()
    now = datetime.now(timezone.utc)

    event = {
        "student_email": student_email,
        "event_type": event_type,
        "source_agent": source_agent,
        "target_agents": target_agents or [],  # empty = broadcast
        "payload": payload,
        "created_at": now,
        "consumed_by": [],  # list of agents that processed it
        "status": "pending",
    }

    result = await db.agent_events.insert_one(event)
    event_id = str(result.inserted_id)
    logger.info(f"[bus] {source_agent} → {event_type} (event {event_id[:8]})")
    return event_id


async def consume(student_email: str, agent_name: str,
                  event_type: str | None = None, limit: int = 50) -> list[dict]:
    """Consume pending events for an agent. Marks them as consumed.

    Returns the events. Each event will be filtered to only those:
    - For this student
    - Targeted at this agent (or broadcast)
    - Not yet consumed by this agent
    - Optionally matching event_type
    """
    db = get_mongo_db()

    query: dict = {
        "student_email": student_email,
        "consumed_by": {"$ne": agent_name},
        "$or": [
            {"target_agents": agent_name},
            {"target_agents": []},  # broadcast
        ],
    }
    if event_type:
        query["event_type"] = event_type

    cursor = db.agent_events.find(query).sort("created_at", 1).limit(limit)
    events = []
    async for ev in cursor:
        ev["_id"] = str(ev["_id"])
        events.append(ev)

    # Mark as consumed
    if events:
        ids = [ev["_id"] for ev in events]
        from bson import ObjectId
        await db.agent_events.update_many(
            {"_id": {"$in": [ObjectId(i) for i in ids]}},
            {"$push": {"consumed_by": agent_name}},
        )

    return events


async def prune_old_events(days: int = 7):
    """Delete events older than N days."""
    db = get_mongo_db()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    result = await db.agent_events.delete_many({"created_at": {"$lt": cutoff}})
    if result.deleted_count > 0:
        logger.info(f"[bus] pruned {result.deleted_count} old events")
