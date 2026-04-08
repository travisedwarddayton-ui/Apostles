"""Run schema migrations on startup. Idempotent — safe to run repeatedly."""

import logging
from pathlib import Path

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def run_migrations():
    """Execute all .cypher migration files in order."""
    driver = get_neo4j()
    migration_files = sorted(MIGRATIONS_DIR.glob("*.cypher"))

    for f in migration_files:
        logger.info(f"Running migration: {f.name}")
        statements = [s.strip() for s in f.read_text().split(";") if s.strip() and not s.strip().startswith("//")]
        with driver.session() as session:
            for stmt in statements:
                if stmt and not stmt.startswith("//"):
                    try:
                        session.run(stmt)
                    except Exception as e:
                        logger.warning(f"Migration statement skipped ({f.name}): {e}")
    logger.info(f"Migrations complete: {len(migration_files)} files")
