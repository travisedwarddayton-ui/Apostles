import os
from pathlib import Path

# Container path (bind-mount of Deathstar-Lakehouse lance/Apostles); host fallback for
# scripts/tests run outside compose.
_HOST_DEFAULT = "/mnt/projects/Deathstar-Lakehouse/lance/Apostles"
LAKEHOUSE_DIR = os.environ.get(
    "LAKEHOUSE_DIR",
    "/lakehouse" if Path("/lakehouse").exists() else _HOST_DEFAULT,
)

# Embedding convention shared with app/populi/embed_materials.py: documents bare,
# queries instructed, local qwen3-embedding-8b, MRL-truncated to CANON_DIM.
EMBED_URL = os.environ.get("POPULI_EMBED_URL", "http://host.docker.internal:8002/v1/embeddings")
EMBED_MODEL = os.environ.get("POPULI_EMBED_MODEL", "qwen3-embedding-8b")
QUERY_INSTRUCT = "Instruct: Given a question, retrieve passages that answer it\nQuery: "
CANON_DIM = int(os.environ.get("LAKEHOUSE_DIM", "2048"))

# Confession -> canon table. Entitlement stays PHYSICAL: a confession absent from a
# student's entitlement set never has its table opened (grounding/sources.py resolves
# the confession list; this module only maps names).
CANON_TABLES = {
    "patristic": "canon_patristic",
    "western": "canon_western",
    "reformed": "canon_reformed",
    "lutheran": "canon_lutheran",
}

# Shelf categories a confessional lens may speak WITH (the tradition's own voice).
# Everything else (judaica / islamica / gnostica / philosophy_classics /
# modern_scholarship) is context: it may inform an answer as labeled background,
# never as a tradition's authority. Single source of truth for both retrieval
# paths — app/patristics/schema.py imports it so the FalkorDB fallback and the
# lakehouse predicate cannot drift apart.
CANON_AUTHORITY_CATS = ["patristic", "liturgical", "scripture_adjacent"]
