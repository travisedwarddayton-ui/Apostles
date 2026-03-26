from neo4j import GraphDatabase

from app.config import settings

neo4j_driver = GraphDatabase.driver(
    settings.neo4j_uri,
    auth=(settings.neo4j_user, settings.neo4j_password),
)


def get_neo4j():
    return neo4j_driver
