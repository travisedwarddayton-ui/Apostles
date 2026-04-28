"""Background worker: periodic sync + mining for all active students.

Scales to thousands of students via:
- Concurrent processing (CONCURRENCY students at a time)
- Priority queue: new students first, then by last_sync_at
- Budget-aware: stops mining if LLM token budget exceeded
- GDS runs on a separate 6-hour cycle, not blocking sync
"""

import asyncio
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_neo4j
from app.sync.run import run_sync_for_student
from app.mining.email_miner import run_mining_for_student
from app.mining.briefing import cache_agent_briefing
from app.mining.gds_runner import run_gds_for_student
from app.schema.migrate import run_migrations

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 900       # 15 minutes
CONCURRENCY = 5                    # Process N students at a time
GDS_INTERVAL_HOURS = 6


async def _process_student(email: str):
    """Full pipeline for one student: sync → mine → brief (event-driven)."""
    # Step 1: Sync new emails
    try:
        await run_sync_for_student(email)
    except Exception:
        logger.exception(f"Sync failed for {email}")

    # Step 2: Mine unmined emails
    new_entities = 0
    try:
        result = await run_mining_for_student(email)
        new_entities = result.get("entities", 0)
        if new_entities > 0:
            logger.info(f"Mining: {new_entities} entities for {email}")
    except Exception:
        logger.exception(f"Mining failed for {email}")

    # Step 3: Regenerate briefing if new data was found, or no briefing exists yet
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run("MATCH (st:Student {email: $email}) RETURN st.briefing AS briefing", email=email).single()
        has_briefing = r and r["briefing"]
    if new_entities > 0 or not has_briefing:
        try:
            await cache_agent_briefing(email)
        except Exception:
            logger.exception(f"Briefing failed for {email}")


async def _process_student_gds(email: str):
    """Run GDS for one student if due (every 6 hours)."""
    try:
        driver = get_neo4j()
        with driver.session() as session:
            r = session.run(
                "MATCH (s:Student {email: $email}) RETURN s.last_gds_run AS last_run",
                email=email,
            ).single()
            last_run = r["last_run"] if r else None

        should_run = True
        if last_run:
            if hasattr(last_run, 'to_native'):
                last_run = last_run.to_native()
            hours = (datetime.now(timezone.utc) - last_run.replace(tzinfo=timezone.utc)).total_seconds() / 3600
            should_run = hours >= GDS_INTERVAL_HOURS

        if should_run:
            logger.info(f"GDS running for {email}")
            result = run_gds_for_student(email)
            logger.info(f"GDS complete for {email}: {result.get('knn_relationships', 0)} KNN, {result.get('pagerank_contacts', 0)} PR")
    except Exception:
        logger.exception(f"GDS failed for {email}")


async def sync_loop():
    """Main worker loop — processes all students concurrently."""
    try:
        run_migrations()
    except Exception:
        logger.exception("Migration warning")

    while True:
        cycle_start = datetime.now(timezone.utc)
        logger.info("Starting sync cycle")
        emails = []

        try:
            driver = get_neo4j()
            with driver.session() as session:
                # Priority order: never-synced first, then oldest sync
                result = session.run(
                    """
                    MATCH (s:Student) WHERE s.refresh_token IS NOT NULL
                    RETURN s.email AS email, s.last_sync_at AS last_sync
                    ORDER BY COALESCE(s.last_sync_at, datetime('1970-01-01')) ASC
                    """
                )
                emails = [record["email"] for record in result]

            if not emails:
                logger.info("No students to sync")
            else:
                logger.info(f"Processing {len(emails)} students (concurrency={CONCURRENCY})")

                # Process in batches of CONCURRENCY
                for i in range(0, len(emails), CONCURRENCY):
                    batch = emails[i:i + CONCURRENCY]
                    await asyncio.gather(
                        *[_process_student(email) for email in batch],
                        return_exceptions=True,
                    )

                # GDS runs sequentially (memory-intensive, can't parallelize projections)
                for email in emails:
                    await _process_student_gds(email)

        except Exception:
            logger.exception("Sync cycle failed")

        duration = (datetime.now(timezone.utc) - cycle_start).total_seconds()
        logger.info(f"Cycle complete: {len(emails)} students in {duration:.0f}s. Sleeping {SYNC_INTERVAL_SECONDS}s")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(sync_loop())
