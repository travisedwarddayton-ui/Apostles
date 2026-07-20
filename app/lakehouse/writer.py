"""Lakehouse WRITE path (G5) — LMS sync writes chunks + embeddings into the
Apostles Lance tables, the mirror of the read scope in ``retrieval.py``.

Every write stamps exactly the scope keys the read path filters on, so a chunk
written here is retrievable there with no translation:

  student_chunks  : student_key (belt) + institution_id (composite) + source/course
  corpus_chunks   : institution_id + content_hash
  student_mentions: student_key + concept_name_key

Idempotency + resource-replace: a resource re-sync must not strand stale chunks
(fewer chunks after a re-extract) or duplicate them. So writes are
delete-by-(student_key, source_rid) then merge_insert on the primary key — the
Lance equivalent of the FalkorDB "DETACH DELETE prior chunks, write fresh".

Vectors are MRL-truncated to CANON_DIM (2048) float16 + L2-normalised, identical
to the query path (``retrieval._query_vec``) and the backfilled tables, so cosine
is comparable across write, read, and canon.

Single-writer discipline (LAKEHOUSE_MIGRATION.md): all live writes route through
the worker; the OCC/manifest-commit model wants few writers, and the sync worker
is already sequential. Callers batch per resource, not per chunk.
"""
from __future__ import annotations

import logging
import os

import numpy as np
import pyarrow as pa

from app.lakehouse.config import CANON_DIM, LAKEHOUSE_DIR
from app.lakehouse.store import get_db, table_exists

logger = logging.getLogger(__name__)

# Lance writes its data files 0600. The web/worker containers run as root, so
# writes are unreadable by the host owner (uid 1000: the DuckDB UI, rsync
# backups, other Deathstar-Lakehouse projects). Re-own freshly-written tables to
# the host uid after a sync. The proper fix is running the writer container as
# the host uid; this is the no-restart mitigation and a no-op once that lands.
_OWNER_UID = int(os.environ.get("LAKEHOUSE_OWNER_UID", "1000"))
_OWNER_GID = int(os.environ.get("LAKEHOUSE_OWNER_GID", "1000"))
_WRITABLE_TABLES = ("student_chunks", "corpus_chunks", "student_mentions")


def finalize_ownership(tables: tuple = _WRITABLE_TABLES) -> None:
    """Re-own the sync-writable Lance tables to the host uid (root-only, non-fatal).
    Call once at the END of a sync batch — never per chunk. Canon tables are static
    and deliberately excluded."""
    try:
        if not hasattr(os, "geteuid") or os.geteuid() != 0:
            return  # not root (e.g. container already runs as host uid) → no-op
    except Exception:
        return
    for name in tables:
        d = os.path.join(LAKEHOUSE_DIR, f"{name}.lance")
        if not os.path.isdir(d):
            continue
        try:
            for root, _dirs, files in os.walk(d):
                try:
                    os.chown(root, _OWNER_UID, _OWNER_GID)
                except OSError:
                    pass
                for f in files:
                    try:
                        os.chown(os.path.join(root, f), _OWNER_UID, _OWNER_GID)
                    except OSError:
                        pass
        except Exception as e:
            logger.warning("[lakehouse.write] finalize_ownership(%s) failed: %s", name, e)

_EMB = pa.list_(pa.float16(), CANON_DIM)

STUDENT_SCHEMA = pa.schema([
    ("chunk_id", pa.string()), ("student_key", pa.string()),
    ("institution_id", pa.string()), ("chunk_idx", pa.int64()),
    ("text", pa.string()), ("source_type", pa.string()),
    ("source_rid", pa.string()), ("source_lms_id", pa.string()),
    ("source_title", pa.string()), ("course_lms_id", pa.string()), ("embedding", _EMB),
])
CORPUS_SCHEMA = pa.schema([
    ("chunk_id", pa.string()), ("institution_id", pa.string()),
    ("content_hash", pa.string()), ("material_title", pa.string()),
    ("text", pa.string()), ("quality", pa.string()), ("embedding", _EMB),
])
MENTION_SCHEMA = pa.schema([
    ("mention_id", pa.string()), ("student_key", pa.string()),
    ("source_rid", pa.string()), ("source_type", pa.string()),
    ("concept_name_key", pa.string()), ("concept_student_email", pa.string()),
])


def _sq(v: str) -> str:
    return "'" + str(v or "").replace("'", "''") + "'"


def _vecs_to_arrow(vecs) -> pa.Array:
    """4096-d (or any ≥CANON_DIM) float vectors → CANON_DIM fp16, L2-normalised.
    Rows with no vector (None) become a zero vector so the column stays fixed-size
    (a zero vector never wins a cosine search — honest 'unembedded')."""
    n = len(vecs)
    out = np.zeros((n, CANON_DIM), dtype=np.float32)
    for i, v in enumerate(vecs):
        if v is None:
            continue
        a = np.asarray(v, dtype=np.float32).ravel()[:CANON_DIM]
        if a.shape[0] < CANON_DIM:
            a = np.pad(a, (0, CANON_DIM - a.shape[0]))
        out[i] = a
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    out = (out / norms).astype(np.float16)
    return pa.array([row for row in out], _EMB)


def _table(name: str, schema: pa.Schema):
    """Fresh handle for writing; create the table on first write. Uses get_db()
    directly (not the read cache) so writes always target the current version."""
    db = get_db()
    if table_exists(name):
        return db.open_table(name)
    return db.create_table(name, schema=schema)


def replace_resource_chunks(student_key: str, institution_id: str, source_rid: str,
                            chunks: list[dict]) -> int:
    """Replace ALL student_chunks rows for one resource. ``chunks`` items:
    {chunk_id, chunk_idx, text, source_type, source_lms_id, source_title,
     course_lms_id, vec(optional)}. Returns rows written."""
    if not student_key or not source_rid:
        return 0
    tbl = _table("student_chunks", STUDENT_SCHEMA)
    # drop any prior chunks for this exact resource under this student (belt)
    try:
        tbl.delete(f"student_key = {_sq(student_key)} AND source_rid = {_sq(source_rid)}")
    except Exception as e:
        logger.warning("[lakehouse.write] student delete failed (%s/%s): %s",
                       student_key, source_rid, e)
    if not chunks:
        return 0
    cols = {
        "chunk_id": pa.array([c["chunk_id"] for c in chunks], pa.string()),
        "student_key": pa.array([student_key] * len(chunks), pa.string()),
        "institution_id": pa.array([institution_id or ""] * len(chunks), pa.string()),
        "chunk_idx": pa.array([int(c.get("chunk_idx", i)) for i, c in enumerate(chunks)], pa.int64()),
        "text": pa.array([c.get("text", "") for c in chunks], pa.string()),
        "source_type": pa.array([c.get("source_type", "LMSResource") for c in chunks], pa.string()),
        "source_rid": pa.array([source_rid] * len(chunks), pa.string()),
        "source_lms_id": pa.array([c.get("source_lms_id", source_rid) for c in chunks], pa.string()),
        "source_title": pa.array([c.get("source_title", "") for c in chunks], pa.string()),
        "course_lms_id": pa.array([c.get("course_lms_id", "") for c in chunks], pa.string()),
        "embedding": _vecs_to_arrow([c.get("vec") for c in chunks]),
    }
    t = pa.table(cols, schema=STUDENT_SCHEMA)
    (tbl.merge_insert("chunk_id").when_matched_update_all()
        .when_not_matched_insert_all().execute(t))
    return len(chunks)


def write_corpus_chunks(institution_id: str, content_hash: str, chunks: list[dict]) -> int:
    """Upsert institution-corpus chunks (shared, deduped by content_hash). Items:
    {chunk_id, material_title, text, quality, vec(optional)}."""
    if not institution_id or not chunks:
        return 0
    tbl = _table("corpus_chunks", CORPUS_SCHEMA)
    # replace semantics: a re-publish of the same content_hash supersedes prior
    # rows (incl. differently-keyed backfill rows), so the corpus stays deduped.
    try:
        tbl.delete(f"institution_id = {_sq(institution_id)} AND content_hash = {_sq(content_hash)}")
    except Exception as e:
        logger.warning("[lakehouse.write] corpus delete failed (%s/%s): %s",
                       institution_id, content_hash, e)
    cols = {
        "chunk_id": pa.array([c["chunk_id"] for c in chunks], pa.string()),
        "institution_id": pa.array([institution_id] * len(chunks), pa.string()),
        "content_hash": pa.array([content_hash or ""] * len(chunks), pa.string()),
        "material_title": pa.array([c.get("material_title", "") for c in chunks], pa.string()),
        "text": pa.array([c.get("text", "") for c in chunks], pa.string()),
        "quality": pa.array([c.get("quality", "") for c in chunks], pa.string()),
        "embedding": _vecs_to_arrow([c.get("vec") for c in chunks]),
    }
    t = pa.table(cols, schema=CORPUS_SCHEMA)
    (tbl.merge_insert("chunk_id").when_matched_update_all()
        .when_not_matched_insert_all().execute(t))
    return len(chunks)


def replace_resource_mentions(student_key: str, source_rid: str,
                              mentions: list[dict]) -> int:
    """Replace student_mentions rows for one resource. Items:
    {concept_name_key, concept_student_email, source_type}. mention_id is derived
    (student_key|source_rid|concept_name_key) so re-sync is idempotent."""
    if not student_key or not source_rid:
        return 0
    tbl = _table("student_mentions", MENTION_SCHEMA)
    try:
        tbl.delete(f"student_key = {_sq(student_key)} AND source_rid = {_sq(source_rid)}")
    except Exception as e:
        logger.warning("[lakehouse.write] mention delete failed: %s", e)
    if not mentions:
        return 0
    def mid(m):
        return f"{student_key}|{source_rid}|{m.get('concept_name_key', '')}"
    cols = {
        "mention_id": pa.array([mid(m) for m in mentions], pa.string()),
        "student_key": pa.array([student_key] * len(mentions), pa.string()),
        "source_rid": pa.array([source_rid] * len(mentions), pa.string()),
        "source_type": pa.array([m.get("source_type", "") for m in mentions], pa.string()),
        "concept_name_key": pa.array([m.get("concept_name_key", "") for m in mentions], pa.string()),
        "concept_student_email": pa.array([m.get("concept_student_email", "") for m in mentions], pa.string()),
    }
    t = pa.table(cols, schema=MENTION_SCHEMA)
    (tbl.merge_insert("mention_id").when_matched_update_all()
        .when_not_matched_insert_all().execute(t))
    return len(mentions)
