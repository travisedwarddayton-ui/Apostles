"""Background worker: periodic sync for all active students."""

import asyncio
import logging

from app.neo4j_driver import get_neo4j
from app.sync.run import run_sync_for_student

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 900  # 15 minutes


async def sync_loop():
    """Continuously sync all students with valid tokens."""
    while True:
        logger.info("Starting sync cycle")
        try:
            driver = get_neo4j()
            with driver.session() as session:
                result = session.run(
                    "MATCH (s:Student) WHERE s.refresh_token IS NOT NULL "
                    "RETURN s.email AS email"
                )
                emails = [record["email"] for record in result]

            for email in emails:
                try:
                    logger.info(f"Syncing {email}")
                    await run_sync_for_student(email)
                except Exception:
                    logger.exception(f"Failed to sync {email}")

        except Exception:
            logger.exception("Sync cycle failed")

        logger.info(f"Sync cycle complete. Sleeping {SYNC_INTERVAL_SECONDS}s")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(sync_loop())
