"""Immutable, versioned document store — the homework document as an append-only
log of binary snapshots in MongoDB.

Engineering invariant: the document is NEVER mutated in place. Every change
appends a NEW immutable version; the current document is a projection (the head).
This makes data loss structurally impossible — every state is preserved and
recoverable via `revert` (which appends the old content forward; it never
deletes). It is also the audit log and the undo/redo history.

Decoupling: this layer is keyed by `doc_id` ONLY. It knows nothing about
assignments, courses, the lifecycle, or the coach. Callers produce a block list
plus a `change` descriptor and append it; they never touch Mongo or encode
binary. Assignments stay pure references in the graph, decoupled from versioning.

Storage: collection `doc_versions` in the `dio` database. One document per
version: { doc_id, seq, parent_seq, content (BSON Binary), content_hash, codec,
change, created_at }. `content` = gzip(serialize(blocks)); serialize is msgpack
when available, else JSON (debuggable, no extra dependency).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Optional

from bson.binary import Binary

from app.mongo_driver import get_db

logger = logging.getLogger(__name__)

_COLLECTION = "doc_versions"

# ── binary codec (gzip(msgpack) preferred, gzip(json) fallback) ─────────────
try:                       # compact + fast when present
    import msgpack         # type: ignore

    _CODEC = "msgpack"

    def _serialize(blocks: list) -> bytes:
        return msgpack.packb(blocks, use_bin_type=True)

    def _deserialize(b: bytes) -> list:
        return msgpack.unpackb(b, raw=False)
except ImportError:        # debuggable, zero new deps
    _CODEC = "json"

    def _serialize(blocks: list) -> bytes:
        return json.dumps(blocks, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def _deserialize(b: bytes) -> list:
        return json.loads(b.decode("utf-8"))


def _encode(blocks: list) -> tuple[bytes, str]:
    """(gzipped binary, content_hash). The hash is over the SERIALIZED (pre-gzip)
    bytes so it is independent of gzip framing — used for integrity + no-op
    dedup."""
    raw = _serialize(blocks or [])
    digest = hashlib.sha256(raw).hexdigest()
    return gzip.compress(raw), digest


def _decode(blob: bytes) -> list:
    return _deserialize(gzip.decompress(bytes(blob)))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _coll():
    return get_db()[_COLLECTION]


async def ensure_indexes() -> None:
    """Idempotent. (doc_id, seq) unique = the append-only spine; doc_id alone for
    head/history lookups."""
    c = _coll()
    await c.create_index([("doc_id", 1), ("seq", 1)], unique=True)
    await c.create_index([("doc_id", 1), ("seq", -1)])


# ── the whole surface the rest of the code sees ─────────────────────────────
async def head_seq(doc_id: str) -> int:
    """The current version number, or -1 if the document has no versions yet."""
    row = await _coll().find_one({"doc_id": doc_id}, sort=[("seq", -1)], projection={"seq": 1})
    return int(row["seq"]) if row else -1


async def head_blocks(doc_id: str) -> list:
    """The current document state (projection of the head version)."""
    row = await _coll().find_one({"doc_id": doc_id}, sort=[("seq", -1)],
                                 projection={"content": 1, "content_hash": 1})
    return _decode(row["content"]) if row else []


async def get_version(doc_id: str, seq: int) -> list:
    row = await _coll().find_one({"doc_id": doc_id, "seq": int(seq)},
                                 projection={"content": 1})
    return _decode(row["content"]) if row else []


async def append_version(doc_id: str, blocks: list, *, change: dict) -> int:
    """Append a new immutable version; return its seq. A change whose content is
    byte-identical to the current head is a no-op (returns the head seq) — so
    re-running an idempotent operation doesn't inflate the history."""
    content, digest = _encode(blocks or [])
    head = await _coll().find_one({"doc_id": doc_id}, sort=[("seq", -1)],
                                  projection={"seq": 1, "content_hash": 1})
    if head and head.get("content_hash") == digest:
        return int(head["seq"])
    seq = (int(head["seq"]) + 1) if head else 0
    await _coll().insert_one({
        "doc_id": doc_id,
        "seq": seq,
        "parent_seq": int(head["seq"]) if head else None,
        "content": Binary(content),
        "content_hash": digest,
        "codec": _CODEC,
        "change": {"kind": str(change.get("kind") or "edit"),
                   "summary": str(change.get("summary") or "")[:280],
                   "actor": str(change.get("actor") or "agent")},
        "created_at": _now(),
    })
    return seq


async def seed_if_empty(doc_id: str, blocks: list) -> Optional[int]:
    """Lazy migration: if a pre-existing document has no versions yet, record its
    CURRENT content as v0 before the next change touches it — so legacy content
    enters the immutable timeline instead of being overwritten. Idempotent: a
    no-op once any version exists."""
    if await head_seq(doc_id) >= 0:
        return None
    return await append_version(doc_id, blocks or [], change={
        "kind": "seed", "summary": "existing content", "actor": "system"})


async def history(doc_id: str, *, limit: int = 200) -> list[dict]:
    """The change log, newest first — metadata only (no content)."""
    cur = _coll().find({"doc_id": doc_id}, projection={"content": 0, "_id": 0}) \
        .sort("seq", -1).limit(limit)
    return [r async for r in cur]


async def revert(doc_id: str, to_seq: int, *, actor: str = "student") -> int:
    """Undo = append the old content FORWARD as a new version. Never deletes, so
    the timeline (and the reverted-from state) stays intact and re-revertible.
    This is the recovery path that would have saved a deleted document."""
    blocks = await get_version(doc_id, to_seq)
    return await append_version(doc_id, blocks, change={
        "kind": "revert", "summary": f"revert to v{to_seq}", "actor": actor})
