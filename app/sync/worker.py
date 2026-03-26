"""Background worker: periodic sync for all active students."""

import asyncio
import logging

from sqlalchemy import select

from app.database import async_session
from app.models.student import Student
from app.sync.run import run_sync_for_student

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 900  # 15 minutes


async def sync_loop():
    """Continuously sync all students with valid tokens."""
    while True:
        logger.info("Starting sync cycle for all active students")
        try:
            async with async_session() as db:
                result = await db.execute(
                    select(Student).where(Student.refresh_token.isnot(None))
                )
                students = result.scalars().all()

                for student in students:
                    try:
                        logger.info(f"Syncing {student.email}")
                        await run_sync_for_student(student.id, db)
                    except Exception:
                        logger.exception(f"Failed to sync {student.email}")

        except Exception:
            logger.exception("Sync cycle failed")

        logger.info(f"Sync cycle complete. Sleeping {SYNC_INTERVAL_SECONDS}s")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(sync_loop())
