"""Anomaly + drift detection — numpy-based, runs every mining cycle."""

import logging
from datetime import datetime, timezone

import numpy as np

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)

# Persistent state (in-memory, reset on restart — could move to MongoDB)
_historical_centroids: dict[str, np.ndarray] = {}  # student_email -> centroid
EMA_ALPHA = 0.1
ANOMALY_THRESHOLD = 0.35
DRIFT_THRESHOLD = 0.15


def detect_anomalies(
    student_email: str,
    new_embeddings: list[list[float]],
    new_subjects: list[str],
) -> list[dict]:
    """Score new emails by distance from existing cluster centroids.

    Returns list of anomalous emails: [{subject, score}]
    """
    if not new_embeddings:
        return []

    # Get existing cluster centroids from Neo4j
    driver = get_neo4j()
    with driver.session() as session:
        result = session.run(
            """
            MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(e:EmailThread)
            WHERE e.embedding IS NOT NULL
            WITH e.category AS cat, collect(e.embedding) AS embeddings
            WHERE size(embeddings) >= 5
            RETURN cat, embeddings
            """,
            email=student_email,
        )

        centroids = []
        for record in result:
            embs = record["embeddings"]
            if embs:
                centroid = np.mean([np.array(e, dtype=np.float32) for e in embs], axis=0)
                centroids.append(centroid)

    if not centroids:
        return []  # No clusters yet — can't detect anomalies

    anomalies = []
    for i, emb in enumerate(new_embeddings):
        vec = np.array(emb, dtype=np.float32)
        # Min distance to any centroid
        distances = [1.0 - float(np.dot(vec, c) / (np.linalg.norm(vec) * np.linalg.norm(c) + 1e-8))
                     for c in centroids]
        min_dist = min(distances)

        if min_dist > ANOMALY_THRESHOLD:
            anomalies.append({
                "subject": new_subjects[i] if i < len(new_subjects) else "?",
                "score": round(min_dist, 3),
            })

    # Write anomaly scores back to Neo4j
    if anomalies:
        with driver.session() as session:
            for a in anomalies:
                session.run(
                    """
                    MATCH (e:EmailThread {subject: $subject, student_email: $email})
                    SET e.anomaly_score = $score
                    """,
                    subject=a["subject"], email=student_email, score=a["score"],
                )

    if anomalies:
        logger.info(f"Detected {len(anomalies)} anomalous emails for {student_email}")
    return anomalies


def detect_drift(
    student_email: str,
    batch_embeddings: list[list[float]],
) -> tuple[float, bool]:
    """Compare batch centroid to historical centroid (EMA).

    Returns (drift_score, is_drifting).
    """
    if not batch_embeddings:
        return 0.0, False

    batch_vecs = [np.array(e, dtype=np.float32) for e in batch_embeddings]
    batch_centroid = np.mean(batch_vecs, axis=0)

    historical = _historical_centroids.get(student_email)

    if historical is None:
        # First run — initialize
        _historical_centroids[student_email] = batch_centroid
        return 0.0, False

    # Cosine distance
    sim = float(np.dot(batch_centroid, historical) / (np.linalg.norm(batch_centroid) * np.linalg.norm(historical) + 1e-8))
    drift_score = 1.0 - sim

    # Update EMA
    _historical_centroids[student_email] = (1 - EMA_ALPHA) * historical + EMA_ALPHA * batch_centroid

    is_drifting = drift_score > DRIFT_THRESHOLD
    if is_drifting:
        logger.info(f"Drift detected for {student_email}: score={drift_score:.3f}")

    return round(drift_score, 4), is_drifting
