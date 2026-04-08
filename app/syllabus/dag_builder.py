"""Build first-level DAGs from syllabus data in Neo4j.

DAG layers:
1. Department → Course (OFFERED_BY)
2. Course → Course (REQUIRES — prerequisite chains)
3. Course → Topic (COVERS — what each course teaches)
4. Topic → Topic (BUILDS_ON — inferred from prerequisite + topic overlap)

The BUILDS_ON relationships are the most valuable — they show how concepts
flow through the curriculum. E.g., "data structures" BUILDS_ON "programming fundamentals"
because CSCI-UA 102 (which COVERS "data structures") REQUIRES CSCI-UA 101
(which COVERS "programming fundamentals").

Run: python -m app.syllabus.dag_builder
"""

import logging

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)


def build_prerequisite_dag() -> dict:
    """Build and verify the prerequisite DAG. Returns stats."""
    driver = get_neo4j()
    stats = {}

    with driver.session() as session:
        # Count existing nodes
        for label in ["Course", "Department", "Topic", "Textbook", "WeeklyTopic", "CourseAssignment"]:
            result = session.run(f"MATCH (n:{label}) RETURN count(n) AS c")
            stats[label] = result.single()["c"]

        # Count relationships
        for rel in ["REQUIRES", "COVERS", "IN_DEPARTMENT", "OFFERED_BY", "HAS_WEEK", "HAS_ASSIGNMENT", "USES_TEXTBOOK"]:
            result = session.run(f"MATCH ()-[r:{rel}]->() RETURN count(r) AS c")
            stats[f"rel_{rel}"] = result.single()["c"]

        # Build BUILDS_ON: if Course A REQUIRES Course B,
        # and A COVERS topic X, and B COVERS topic Y,
        # then X BUILDS_ON Y
        result = session.run(
            """
            MATCH (a:Course)-[:REQUIRES]->(b:Course)
            MATCH (a)-[:COVERS]->(topicA:Topic)
            MATCH (b)-[:COVERS]->(topicB:Topic)
            WHERE topicA <> topicB
            MERGE (topicA)-[:BUILDS_ON]->(topicB)
            RETURN count(*) AS edges_created
            """
        )
        stats["builds_on_edges"] = result.single()["edges_created"]

        # Find root courses (no prerequisites)
        result = session.run(
            """
            MATCH (c:Course)
            WHERE NOT (c)-[:REQUIRES]->()
            AND c.university = 'nyu.edu'
            RETURN count(c) AS root_courses
            """
        )
        stats["root_courses"] = result.single()["root_courses"]

        # Find terminal courses (nothing requires them)
        result = session.run(
            """
            MATCH (c:Course)
            WHERE NOT ()-[:REQUIRES]->(c)
            AND c.university = 'nyu.edu'
            RETURN count(c) AS terminal_courses
            """
        )
        stats["terminal_courses"] = result.single()["terminal_courses"]

        # Find longest prerequisite chain
        result = session.run(
            """
            MATCH path = (c:Course)-[:REQUIRES*]->(root:Course)
            WHERE NOT (root)-[:REQUIRES]->()
            AND c.university = 'nyu.edu'
            RETURN c.code AS course, length(path) AS chain_length
            ORDER BY chain_length DESC
            LIMIT 5
            """
        )
        stats["longest_chains"] = [
            {"course": r["course"], "depth": r["chain_length"]}
            for r in result
        ]

    logger.info(f"DAG stats: {stats}")
    return stats


def get_prerequisite_tree(course_code: str) -> dict:
    """Get the full prerequisite tree for a course (recursive)."""
    driver = get_neo4j()

    with driver.session() as session:
        result = session.run(
            """
            MATCH path = (c:Course {code: $code})-[:REQUIRES*0..10]->(prereq:Course)
            WITH nodes(path) AS chain
            UNWIND chain AS node
            WITH DISTINCT node
            OPTIONAL MATCH (node)-[:REQUIRES]->(req:Course)
            RETURN node.code AS code, node.title AS title,
                   collect(req.code) AS requires
            """,
            code=course_code,
        )

        tree = {}
        for r in result:
            tree[r["code"]] = {
                "title": r["title"],
                "requires": r["requires"],
            }

    return tree


def get_topic_dag(department_code: str = None) -> dict:
    """Get the topic dependency DAG, optionally filtered by department."""
    driver = get_neo4j()

    with driver.session() as session:
        where = ""
        params = {}
        if department_code:
            where = "WHERE c.department_code = $dept"
            params["dept"] = department_code

        # Topics and their dependencies
        result = session.run(
            f"""
            MATCH (c:Course)-[:COVERS]->(t:Topic)
            {where}
            WITH t, collect(DISTINCT c.code) AS courses
            OPTIONAL MATCH (t)-[:BUILDS_ON]->(dep:Topic)
            RETURN t.name AS topic, courses,
                   collect(DISTINCT dep.name) AS depends_on
            ORDER BY size(courses) DESC
            """,
            **params,
        )

        topics = []
        for r in result:
            topics.append({
                "topic": r["topic"],
                "courses": r["courses"],
                "depends_on": r["depends_on"],
            })

    return {"topics": topics, "count": len(topics)}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    stats = build_prerequisite_dag()
    print(f"\nDAG Statistics:")
    for k, v in stats.items():
        print(f"  {k}: {v}")
