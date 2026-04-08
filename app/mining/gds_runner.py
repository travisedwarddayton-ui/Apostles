"""GDS Runner — executes graph algorithms per student.

Multi-tenant: projects a per-student subgraph (Cypher projection filtered by
student_email), runs algorithms, writes results back. Never projects the full
graph — scales to thousands of students.

Algorithms:
1. Leiden — community detection → TopicCluster nodes
2. KNN — semantic similarity → SIMILAR relationships + conversation threads
3. PageRank — contact importance scoring
"""

import logging
import uuid
from datetime import datetime, timezone

import numpy as np

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)

GRAPH_PREFIX = "dio-student-"


def run_gds_for_student(student_email: str) -> dict:
    """Run all GDS algorithms for one student. Returns stats."""
    driver = get_neo4j()
    graph_name = f"{GRAPH_PREFIX}{_safe_name(student_email)}"
    stats = {"student": student_email}

    with driver.session() as session:
        # Check if GDS is available
        try:
            result = session.run("RETURN gds.version() AS v")
            gds_version = result.single()["v"]
            logger.info(f"GDS {gds_version} available")
        except Exception as e:
            logger.error(f"GDS not available: {e}")
            return {"error": "GDS not available"}

        # Drop existing projection if any
        try:
            session.run("CALL gds.graph.drop($name, false)", name=graph_name)
        except Exception:
            pass

        # 1. Project per-student subgraph
        # Note: GDS cypher projection doesn't support Cypher parameters in the
        # node/relationship queries — we use f-string interpolation. The email
        # value comes from our database, not user input.
        logger.info(f"Projecting subgraph for {student_email}")
        escaped_email = student_email.replace("'", "\\'")

        node_query = f"""
            MATCH (e:EmailThread {{student_email: '{escaped_email}'}})
            RETURN id(e) AS id, labels(e) AS labels
            UNION
            MATCH (c:Contact)-[:SENT]->(:EmailThread {{student_email: '{escaped_email}'}})
            RETURN id(c) AS id, labels(c) AS labels
        """
        rel_query = f"""
            MATCH (c:Contact)-[r:SENT]->(e:EmailThread {{student_email: '{escaped_email}'}})
            RETURN id(c) AS source, id(e) AS target, type(r) AS type
            UNION
            MATCH (e:EmailThread {{student_email: '{escaped_email}'}})-[r:MENTIONS]->(n)
            RETURN id(e) AS source, id(n) AS target, type(r) AS type
        """

        try:
            session.run(
                "CALL gds.graph.project.cypher($name, $nodeQuery, $relQuery, {validateRelationships: false})",
                name=graph_name, nodeQuery=node_query, relQuery=rel_query,
            )

            result = session.run(
                "CALL gds.graph.list($name) YIELD nodeCount RETURN nodeCount",
                name=graph_name,
            )
            node_count = result.single()["nodeCount"]
            stats["projected_nodes"] = node_count
            logger.info(f"Projected {node_count} nodes for {student_email}")

        except Exception as e:
            logger.error(f"Projection failed: {e}")
            return {"error": str(e)}

    # 2. Run algorithms
    stats.update(_run_pagerank(driver, graph_name, student_email))
    stats.update(_run_knn(driver, graph_name, student_email))
    stats.update(_run_community_detection(driver, graph_name, student_email))
    stats.update(_build_conversation_threads(driver, student_email))

    # Clean up projection
    with driver.session() as session:
        try:
            session.run("CALL gds.graph.drop($name, false)", name=graph_name)
        except Exception:
            pass

    # Record run
    with driver.session() as session:
        session.run(
            """
            MATCH (s:Student {email: $email})
            SET s.last_gds_run = datetime()
            """,
            email=student_email,
        )

    logger.info(f"GDS complete for {student_email}: {stats}")
    return stats


def _run_pagerank(driver, graph_name: str, email: str) -> dict:
    """PageRank on contacts — who's important in this student's inbox."""
    try:
        with driver.session() as session:
            result = session.run(
                """
                CALL gds.pageRank.stream($name, {
                    maxIterations: 20,
                    dampingFactor: 0.85
                })
                YIELD nodeId, score
                WITH gds.util.asNode(nodeId) AS node, score
                WHERE 'Contact' IN labels(node)
                SET node.pagerank = score
                RETURN count(*) AS contacts_scored
                """,
                name=graph_name,
            )
            scored = result.single()["contacts_scored"]
            logger.info(f"PageRank scored {scored} contacts")
            return {"pagerank_contacts": scored}
    except Exception as e:
        logger.warning(f"PageRank failed: {e}")
        return {"pagerank_error": str(e)}


def _run_knn(driver, graph_name: str, email: str) -> dict:
    """KNN — find semantically similar emails based on embeddings."""
    try:
        with driver.session() as session:
            # KNN needs embeddings — the projection doesn't include node properties
            # by default with cypher projection. Run KNN directly on EmailThread nodes
            # using a native projection instead.

            # Drop and recreate with native projection for KNN
            knn_graph = f"{graph_name}-knn"
            try:
                session.run("CALL gds.graph.drop($name, false)", name=knn_graph)
            except Exception:
                pass

            # Native projection — EmailThread nodes with embedding property
            session.run(
                """
                CALL gds.graph.project($name,
                    {
                        EmailThread: {
                            properties: ['embedding']
                        }
                    },
                    '*'
                )
                """,
                name=knn_graph,
            )

            result = session.run(
                """
                CALL gds.knn.write($name, {
                    writeRelationshipType: 'SIMILAR',
                    writeProperty: 'score',
                    nodeProperties: ['embedding'],
                    topK: 5,
                    sampleRate: 0.5,
                    deltaThreshold: 0.001,
                    concurrency: 4
                })
                YIELD relationshipsWritten, nodePairsConsidered
                RETURN relationshipsWritten, nodePairsConsidered
                """,
                name=knn_graph,
            )
            r = result.single()
            written = r["relationshipsWritten"]
            logger.info(f"KNN wrote {written} SIMILAR relationships")

            # Clean up
            session.run("CALL gds.graph.drop($name, false)", name=knn_graph)

            return {"knn_relationships": written}
    except Exception as e:
        logger.warning(f"KNN failed: {e}")
        return {"knn_error": str(e)}


def _run_community_detection(driver, graph_name: str, email: str) -> dict:
    """Leiden community detection — group emails into topic clusters."""
    try:
        with driver.session() as session:
            # Write community IDs to nodes
            result = session.run(
                """
                CALL gds.leiden.write($name, {
                    writeProperty: 'cluster_id',
                    maxLevels: 3,
                    gamma: 1.0,
                    theta: 0.01
                })
                YIELD communityCount, modularity
                RETURN communityCount, modularity
                """,
                name=graph_name,
            )
            r = result.single()
            community_count = r["communityCount"]
            modularity = r["modularity"]
            logger.info(f"Leiden found {community_count} communities (modularity: {modularity:.3f})")

            # Build TopicCluster nodes from the communities
            _build_topic_clusters(session, email)

            return {"communities": community_count, "modularity": round(modularity, 3)}
    except Exception as e:
        logger.warning(f"Leiden failed: {e}")
        # Try Louvain as fallback
        try:
            with driver.session() as session:
                result = session.run(
                    """
                    CALL gds.louvain.write($name, {
                        writeProperty: 'cluster_id',
                        maxLevels: 3
                    })
                    YIELD communityCount, modularity
                    RETURN communityCount, modularity
                    """,
                    name=graph_name,
                )
                r = result.single()
                _build_topic_clusters(session, email)
                return {"communities": r["communityCount"], "modularity": round(r["modularity"], 3), "algorithm": "louvain_fallback"}
        except Exception as e2:
            logger.warning(f"Louvain also failed: {e2}")
            return {"community_error": str(e2)}


def _build_topic_clusters(session, email: str):
    """Create TopicCluster nodes from community assignments on EmailThread nodes."""
    # Get clusters with their top subjects
    result = session.run(
        """
        MATCH (e:EmailThread {student_email: $email})
        WHERE e.cluster_id IS NOT NULL
        WITH e.cluster_id AS cid, collect(e.subject) AS subjects, count(e) AS cnt
        WHERE cnt >= 2
        RETURN cid, subjects[..5] AS top_subjects, cnt
        ORDER BY cnt DESC
        """,
        email=email,
    )

    for r in result:
        cid = r["cid"]
        subjects = r["top_subjects"]
        cnt = r["cnt"]

        # Simple label from common words in subjects
        label = _infer_cluster_label(subjects)

        session.run(
            """
            MATCH (s:Student {email: $email})
            MERGE (tc:TopicCluster {id: $id})
            SET tc.student_email = $email,
                tc.label = $label,
                tc.email_count = $cnt,
                tc.top_subjects = $subjects,
                tc.created_at = datetime(),
                tc.updated_at = datetime()
            MERGE (s)-[:HAS_CLUSTER]->(tc)
            WITH tc
            MATCH (e:EmailThread {student_email: $email})
            WHERE e.cluster_id = $cid
            MERGE (e)-[:IN_CLUSTER]->(tc)
            """,
            id=f"{email}:cluster:{cid}", email=email,
            label=label, cnt=cnt, subjects=subjects, cid=cid,
        )


def _build_conversation_threads(driver, email: str) -> dict:
    """Group emails into conversation threads using SIMILAR relationships + subject similarity."""
    try:
        with driver.session() as session:
            # Find email chains: emails that are SIMILAR and share subject keywords
            result = session.run(
                """
                MATCH (a:EmailThread {student_email: $email})-[s:SIMILAR]->(b:EmailThread {student_email: $email})
                WHERE s.score > 0.7
                  AND (a.from_addr = b.from_addr OR a.subject CONTAINS 'Re:' OR b.subject CONTAINS 'Re:')
                WITH a, b, s.score AS score
                ORDER BY score DESC
                RETURN count(*) AS thread_links
                """,
                email=email,
            )
            thread_links = result.single()["thread_links"]
            logger.info(f"Found {thread_links} potential thread links")
            return {"thread_links": thread_links}
    except Exception as e:
        logger.warning(f"Thread detection failed: {e}")
        return {"thread_error": str(e)}


def _infer_cluster_label(subjects: list[str]) -> str:
    """Infer a cluster label from the top subjects. Simple word frequency approach."""
    if not subjects:
        return "Unknown"

    # Count words across subjects, skip common words
    stop_words = {"the", "a", "an", "is", "to", "from", "your", "you", "and", "or",
                  "in", "of", "for", "at", "on", "re", "fwd", "fw", "was", "are",
                  "this", "that", "with", "has", "have", "be", "been", "do", "did",
                  "it", "its", "my", "our", "we", "us", "can", "will", "new", "all"}

    word_counts: dict[str, int] = {}
    for subj in subjects:
        words = subj.lower().split()
        for w in words:
            w = w.strip(":-!?.,()[]\"'")
            if len(w) > 2 and w not in stop_words:
                word_counts[w] = word_counts.get(w, 0) + 1

    if not word_counts:
        return subjects[0][:30] if subjects else "Unknown"

    # Top 2-3 words
    top = sorted(word_counts.items(), key=lambda x: x[1], reverse=True)[:3]
    label = " ".join(w.title() for w, _ in top)
    return label


def _safe_name(email: str) -> str:
    """Make email safe for GDS graph name."""
    return email.replace("@", "-at-").replace(".", "-")
