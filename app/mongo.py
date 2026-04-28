"""MongoDB removed — all data now lives in Neo4j. This module is a tombstone."""

raise ImportError(
    "app.mongo is removed. Use app.neo4j_driver.get_neo4j() instead."
)
