"""Embedding service using sentence-transformers (local, free, no API key).

Creates vector embeddings for emails and calendar events, stored directly
on Neo4j nodes. Enables semantic similarity search across the graph.
"""

import logging
from functools import lru_cache

from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)

MODEL_NAME = "all-MiniLM-L6-v2"  # 384 dimensions, fast, good quality
VECTOR_DIMENSIONS = 384


@lru_cache(maxsize=1)
def get_model() -> SentenceTransformer:
    """Load the embedding model (cached — loads once)."""
    logger.info(f"Loading embedding model: {MODEL_NAME}")
    return SentenceTransformer(MODEL_NAME)


def embed_text(text: str) -> list[float]:
    """Embed a single text string into a vector."""
    model = get_model()
    return model.encode(text, normalize_embeddings=True).tolist()


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a batch of texts into vectors."""
    model = get_model()
    return model.encode(texts, normalize_embeddings=True, batch_size=32).tolist()


def embed_email(subject: str, from_addr: str | None, snippet: str | None) -> list[float]:
    """Create a semantic embedding for an email from its key fields."""
    parts = []
    if subject:
        parts.append(f"Subject: {subject}")
    if from_addr:
        parts.append(f"From: {from_addr}")
    if snippet:
        parts.append(snippet[:500])
    text = " | ".join(parts) if parts else "empty"
    return embed_text(text)


def embed_calendar_event(title: str, location: str | None) -> list[float]:
    """Create a semantic embedding for a calendar event."""
    parts = [title]
    if location:
        parts.append(f"Location: {location}")
    return embed_text(" | ".join(parts))
