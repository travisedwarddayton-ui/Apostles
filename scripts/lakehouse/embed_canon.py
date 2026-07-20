"""G2: re-embed staged canon chunks and load them into the Deathstar-Lakehouse.

Reads G1 staging parquet (text + metadata), embeds every chunk with the local
qwen3-embedding-8b (:8002, OpenAI-compatible; docs embedded bare per
app/populi/embed_materials.py convention), optionally MRL-truncates + renormalizes
to a smaller dim, stores float16 vectors in lance/Apostles/<table>, and builds
vector + FTS + scalar indexes at the end.

Resumable: g2_ledger.jsonl in the staging dir records completed shards;
merge_insert on chunk_id makes re-runs idempotent.

  embed_canon.py --staging .../staging/Apostles/patristic_data --table canon_patristic --dim 2048
  embed_canon.py --pf2 --staging .../patristic_data        # MRL truncation quality check
"""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import lancedb

EMBED_URL = "http://localhost:8002/v1/embeddings"
MODEL = "qwen3-embedding-8b"
NATIVE_DIM = 4096
LAKE = Path("/mnt/projects/Deathstar-Lakehouse/lance")
BATCH = 32
INFLIGHT = 4
MAX_CHARS = 8000  # max_model_len=8192 tokens; hard guard for dense scripts (Greek)


SWAP_URL = "http://localhost:8098/ensure"
_ensure_lock = asyncio.Lock()


async def _ensure_embed(client: httpx.AsyncClient) -> None:
    """Re-claim the card for embedding (GPU ownership granted 2026-07-19 — the
    batch holds the card; live chat callers fall back to lexical/cache while it
    runs). Single-flight: with 4 in-flight batches, only ONE task posts the
    ensure — concurrent ensures serialized against an already-swapping service
    were wedging every task for minutes."""
    if _ensure_lock.locked():
        async with _ensure_lock:  # wait for the in-progress ensure, don't re-post
            return
    async with _ensure_lock:
        try:
            r = await client.post(SWAP_URL, json={"mode": "embed"}, timeout=120)
            print(f"[embed] ensure(embed) -> {r.text[:80]}", flush=True)
        except Exception as e:
            print(f"[embed] swap-to-embed request failed: {e}", flush=True)


async def embed_batch(client: httpx.AsyncClient, texts: list) -> np.ndarray:
    payload = [t[:MAX_CHARS] if t else " " for t in texts]
    for attempt in range(12):
        try:
            r = await client.post(EMBED_URL, json={"model": MODEL, "input": payload}, timeout=300)
            r.raise_for_status()
            data = r.json()["data"]
            return np.array([d["embedding"] for d in data], dtype=np.float32)
        except (httpx.ConnectError, httpx.HTTPStatusError, httpx.ReadTimeout) as e:
            # Embedder likely evicted by a chat-mode swap — take the card back.
            print(f"[embed] embedder unreachable (attempt {attempt+1}): {type(e).__name__}; "
                  f"re-claiming card", flush=True)
            await _ensure_embed(client)
            await asyncio.sleep(15)
        except Exception:
            if attempt >= 4:
                raise
            await asyncio.sleep(5 * (attempt + 1))
    raise RuntimeError("embedder unreachable after 12 attempts incl. swap re-claims")


def mrl(vecs: np.ndarray, dim: int) -> np.ndarray:
    v = vecs[:, :dim]
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return v / n


async def pf2(staging: Path) -> None:
    """MRL check: overlap@10 of 2048-truncated vs native-4096 neighbourhoods."""
    shards = sorted(staging.glob("chunks-*.parquet"))
    rng = np.random.default_rng(7)
    texts = []
    for s in rng.choice(shards, size=min(6, len(shards)), replace=False):
        col = pq.read_table(s, columns=["text"]).column("text").to_pylist()
        texts.extend(col[:40])
    texts = [t for t in texts if t and len(t) > 50][:192]
    async with httpx.AsyncClient() as c:
        full = np.vstack([await embed_batch(c, texts[i:i + BATCH]) for i in range(0, len(texts), BATCH)])
    full = mrl(full, NATIVE_DIM)
    trunc = mrl(full, 2048)
    q = rng.choice(len(texts), size=32, replace=False)
    overlaps = []
    for qi in q:
        top_f = set(np.argsort(-(full @ full[qi]))[1:11])
        top_t = set(np.argsort(-(trunc @ trunc[qi]))[1:11])
        overlaps.append(len(top_f & top_t) / 10)
    print(json.dumps({"pf2_overlap_at_10": round(float(np.mean(overlaps)), 4),
                      "n_docs": len(texts), "n_queries": len(q)}))


async def run(staging: Path, table_name: str, dim: int) -> int:
    db = lancedb.connect(LAKE / "Apostles")
    schema = pa.schema([
        ("chunk_id", pa.string()), ("father_slug", pa.string()), ("tradition", pa.string()),
        ("category", pa.string()), ("work_slug", pa.string()), ("work_title", pa.string()),
        ("ref", pa.string()), ("text", pa.string()),
        ("embedding", pa.list_(pa.float16(), dim)),
        ("embed_model", pa.string()), ("embed_dim", pa.int32()),
    ])
    existing = db.list_tables().tables if hasattr(db.list_tables(), "tables") else db.table_names()
    tbl = db.open_table(table_name) if table_name in existing else db.create_table(table_name, schema=schema)

    ledger_path = staging / "g2_ledger.jsonl"
    done = set()
    if ledger_path.exists():
        with open(ledger_path) as f:
            done = {json.loads(l)["shard"] for l in f if l.strip()}
    ledger = open(ledger_path, "a")

    shards = sorted(staging.glob("chunks-*.parquet"))
    todo = [s for s in shards if s.name not in done]
    total_rows = 0
    t0 = time.time()
    sem = asyncio.Semaphore(INFLIGHT)

    async with httpx.AsyncClient() as client:
        async def embed_shard(shard: Path):
            t = pq.read_table(shard)
            texts = t.column("text").to_pylist()
            async def one(i):
                async with sem:
                    return await embed_batch(client, texts[i:i + BATCH])
            parts = await asyncio.gather(*[one(i) for i in range(0, len(texts), BATCH)])
            vecs = mrl(np.vstack(parts), dim).astype(np.float16)
            return t, vecs

        for n, shard in enumerate(todo):
            t, vecs = await embed_shard(shard)
            rows = t.append_column("embedding", pa.array(list(vecs), pa.list_(pa.float16(), dim)))
            rows = rows.append_column("embed_model", pa.array([MODEL] * len(t)))
            rows = rows.append_column("embed_dim", pa.array([dim] * len(t), pa.int32()))
            tbl.merge_insert("chunk_id").when_matched_update_all().when_not_matched_insert_all().execute(rows)
            total_rows += len(t)
            ledger.write(json.dumps({"shard": shard.name, "rows": len(t)}) + "\n")
            ledger.flush()
            if n % 20 == 0:
                rate = total_rows / max(time.time() - t0, 1)
                eta_min = (sum(pq.read_metadata(s).num_rows for s in todo[n + 1:]) / max(rate, 1)) / 60 if rate else -1
                print(f"[g2:{table_name}] shard {n+1}/{len(todo)} rows={total_rows} "
                      f"rate={rate:.0f}/s eta={eta_min:.0f}min", flush=True)

    ledger.close()
    expected = json.loads((staging / "manifest.json").read_text())["extracted"]
    count = tbl.count_rows()
    print(f"[g2:{table_name}] embed done: table={count} expected={expected}", flush=True)

    print(f"[g2:{table_name}] building indexes...", flush=True)
    err = None
    try:
        tbl.create_index(metric="cosine", vector_column_name="embedding")
    except Exception as e:
        err = f"vector index: {e}"
    try:
        from lancedb.index import FTS
        tbl.create_index("text", config=FTS())
    except Exception as e:
        err = (err or "") + f" | fts: {e}"
    for col in ("father_slug", "work_slug", "tradition"):
        try:
            tbl.create_scalar_index(col)
        except Exception as e:
            err = (err or "") + f" | scalar {col}: {e}"
    status = {"table": table_name, "rows": count, "expected": expected,
              "parity": count == expected, "dim": dim, "index_errors": err}
    (staging / "g2_manifest.json").write_text(json.dumps(status, indent=2))
    print(f"[g2:{table_name}] DONE {json.dumps(status)}", flush=True)
    return 0 if status["parity"] else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--staging", required=True)
    ap.add_argument("--table")
    ap.add_argument("--dim", type=int, default=2048)
    ap.add_argument("--pf2", action="store_true")
    args = ap.parse_args()
    if args.pf2:
        asyncio.run(pf2(Path(args.staging)))
        return 0
    return asyncio.run(run(Path(args.staging), args.table, args.dim))


if __name__ == "__main__":
    sys.exit(main())
