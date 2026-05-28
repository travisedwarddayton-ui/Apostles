"""Embedding service using sentence-transformers (local, free, no API key).

Creates vector embeddings for text-bearing graph nodes (chunks,
announcements, discussions, assignments) so the chat agents can do
semantic retrieval across everything the student has, not just chunks.

Runs on **CPU** — the GPU is owned by Qwen3-Coder-30B (saturating one
4090). Per-question embedding latency on CPU is ~1-2s, which is
negligible against the 2-5s Qwen synthesis that follows it. One-time
re-embedding of the whole graph is a ~30-minute batch job, run via
`scripts/reembed_all.py`.

Canonical embedder per the project's GPU-blocked plan
([[project_gpu_workload]], [[local_llm_server]]) is
**Qwen3-Embedding-8B** at 4096-dim — same model used by the hivemind
chat-persist hook and the incose-ontology LanceDB store, so cross-
system retrieval stays in the same vector space.
"""

import logging
import os
from functools import lru_cache

from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)

# Qwen3-Embedding-8B — 4096-dim, the canonical embedder in this
# environment (hivemind + incose-ontology already use it). CPU-only
# here so it doesn't fight Qwen3-Coder-30B for VRAM on the single 4090.
# Override via DIO_EMBED_MODEL / DIO_EMBED_DIM env if a smaller model
# is needed (e.g. development boxes without the 16GB RAM headroom).
MODEL_NAME = os.environ.get("DIO_EMBED_MODEL", "Qwen/Qwen3-Embedding-8B")
VECTOR_DIMENSIONS = int(os.environ.get("DIO_EMBED_DIM", "4096"))
EMBED_DEVICE = os.environ.get("DIO_EMBED_DEVICE", "cpu")


@lru_cache(maxsize=1)
def get_model() -> SentenceTransformer:
    """Load the embedding model on CPU (cached — loads once per process).

    First call cold-loads ~16GB of weights from the HF cache and
    blocks for 10-30s; subsequent calls are millisecond-fast tensor
    ops against the resident model.
    """
    logger.info("Loading embedding model: %s (device=%s, dim=%d)",
                MODEL_NAME, EMBED_DEVICE, VECTOR_DIMENSIONS)
    kwargs: dict = {"device": EMBED_DEVICE}
    if EMBED_DEVICE.startswith("cuda"):
        # 8B params * fp32 = ~32GB → doesn't fit in 24GB on a 4090.
        # bf16 halves it to ~16GB with negligible quality loss for embeddings.
        import torch
        kwargs["model_kwargs"] = {"torch_dtype": torch.bfloat16}
    model = SentenceTransformer(MODEL_NAME, **kwargs)
    if EMBED_DEVICE.startswith("cuda"):
        # LMS chunks are pre-truncated at ~1500 chars (≈400 tokens). Capping
        # max_seq_length keeps activation memory bounded on the 4090 — without
        # this, occasional long batches OOM at allocation time.
        model.max_seq_length = 512
    return model


def embed_text(text: str) -> list[float]:
    """Embed a single text string into a vector."""
    model = get_model()
    return model.encode(text, normalize_embeddings=True).tolist()


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a batch of texts into vectors."""
    model = get_model()
    bs = 8 if EMBED_DEVICE.startswith("cuda") else 32
    return model.encode(texts, normalize_embeddings=True, batch_size=bs).tolist()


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
