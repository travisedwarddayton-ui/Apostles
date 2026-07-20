"""G3-embed: fill embeddings for student_chunks + corpus_chunks (NULL after the
text-only ingest). Small tables (~11k rows total) — embeds everything present and
merge_inserts back; idempotent, safe to re-run.
"""
import asyncio
import json
import sys

import httpx
import numpy as np
import pyarrow as pa
import lancedb

EMBED_URL = "http://localhost:8002/v1/embeddings"
MODEL = "qwen3-embedding-8b"
DIM = 2048
BATCH = 32
LAKE = "/mnt/projects/Deathstar-Lakehouse/lance/Apostles"


async def embed_all(texts):
    out = []
    async with httpx.AsyncClient() as c:
        for i in range(0, len(texts), BATCH):
            payload = [t[:8000] if t else " " for t in texts[i:i + BATCH]]
            for attempt in range(5):
                try:
                    r = await c.post(EMBED_URL, json={"model": MODEL, "input": payload}, timeout=300)
                    r.raise_for_status()
                    out.append(np.array([d["embedding"] for d in r.json()["data"]], dtype=np.float32))
                    break
                except Exception:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(5 * (attempt + 1))
    v = np.vstack(out)[:, :DIM]
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return (v / n).astype(np.float16)


async def main() -> int:
    db = lancedb.connect(LAKE)
    report = {}
    for name in ("student_chunks", "corpus_chunks"):
        tbl = db.open_table(name)
        rows = tbl.search().limit(1_000_000).to_list()
        vecs = await embed_all([r.get("text") or " " for r in rows])
        schema = tbl.schema
        cols = {}
        for f in schema:
            if f.name == "embedding":
                cols[f.name] = pa.array([v for v in vecs], pa.list_(pa.float16(), DIM))
            else:
                cols[f.name] = pa.array([r.get(f.name) for r in rows], f.type)
        upd = pa.table(cols, schema=schema)
        (tbl.merge_insert("chunk_id").when_matched_update_all()
            .when_not_matched_insert_all().execute(upd))
        report[name] = {"rows": len(rows), "dim": DIM}
        print(f"[g3-embed] {name}: {len(rows)} rows embedded", flush=True)
    print(json.dumps(report), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
