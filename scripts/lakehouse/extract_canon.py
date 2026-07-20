"""G1 canon extraction: FalkorDB graph -> staging parquet (text + metadata, no embeddings).

Connects to a FalkorDB instance (temp container loaded from an RDB dump, or the live
instance) and streams chunk rows to parquet shards with a resumable on-disk ledger.

Resumability: ledger.jsonl in the output dir records one line per completed page
{work_slug, last_id, rows, shard}. On restart, completed works are skipped and a
partially extracted work resumes from its last keyed id. Old embeddings are
deliberately NOT extracted (re-embedding at a unified dim is the point — see
docs/LAKEHOUSE_MIGRATION.md).

Usage:
  extract_canon.py --graph patristic_data --port 6390 --out /mnt/projects/apostles-lakehouse/staging/patristic_data
"""
import argparse
import json
import sys
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from falkordb import FalkorDB

PAGE = 2000
MEM_ABORT_KB = 8 * 1024 * 1024  # abort if host MemAvailable drops below 8 GB


def mem_available_kb() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable"):
                return int(line.split()[1])
    return 1 << 62


def wait_ready(host: str, port: int, timeout: int = 14400) -> FalkorDB:
    """Wait for redis to finish loading the RDB (PING errors with LOADING until done)."""
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            db = FalkorDB(host=host, port=port)
            db.connection.ping()
            return db
        except Exception as e:  # LOADING / connection refused during startup
            last_err = e
            time.sleep(5)
    raise RuntimeError(f"FalkorDB not ready after {timeout}s: {last_err}")


def rows_from(result) -> list:
    return result.result_set or []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=6390)
    ap.add_argument("--out", required=True)
    ap.add_argument("--page", type=int, default=PAGE)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ledger_path = out / "ledger.jsonl"

    db = wait_ready(args.host, args.port)
    g = db.select_graph(args.graph)

    total = rows_from(g.ro_query("MATCH (c:PatristicChunk) RETURN count(c)"))[0][0]
    works = rows_from(g.ro_query(
        "MATCH (f:Father)-[:WROTE]->(w:Work) "
        "RETURN f.slug, f.tradition, f.category, w.slug, w.title ORDER BY w.slug"
    ))
    print(f"[extract] graph={args.graph} chunks={total} works={len(works)}", flush=True)

    # Discovery snapshot (schema drift guard for later graphs)
    labels = [r[0] for r in rows_from(g.ro_query("CALL db.labels()"))]
    (out / "discovery.json").write_text(json.dumps(
        {"graph": args.graph, "chunk_count": total, "works": len(works), "labels": labels}, indent=2))

    # Load ledger for resume
    done_pages = []
    if ledger_path.exists():
        with open(ledger_path) as f:
            done_pages = [json.loads(line) for line in f if line.strip()]
    completed_works = {p["work_slug"] for p in done_pages if p.get("work_done")}
    last_id_by_work = {}
    for p in done_pages:
        last_id_by_work[p["work_slug"]] = p["last_id"]

    extracted = sum(p["rows"] for p in done_pages)
    shard_idx = len({p["shard"] for p in done_pages}) if done_pages else 0
    ledger = open(ledger_path, "a")

    schema = pa.schema([
        ("chunk_id", pa.string()), ("father_slug", pa.string()), ("tradition", pa.string()),
        ("category", pa.string()), ("work_slug", pa.string()), ("work_title", pa.string()),
        ("ref", pa.string()), ("text", pa.string()),
    ])

    for f_slug, tradition, category, w_slug, w_title in works:
        if w_slug in completed_works:
            continue
        last_id = last_id_by_work.get(w_slug, "")
        while True:
            if mem_available_kb() < MEM_ABORT_KB:
                print("[extract] ABORT: host MemAvailable < 8GB", flush=True)
                return 2
            res = rows_from(g.ro_query(
                "MATCH (w:Work {slug:$w})-[:HAS_CHUNK]->(c:PatristicChunk) "
                "WHERE c.id > $last RETURN c.id, c.ref, c.text ORDER BY c.id LIMIT $lim",
                {"w": w_slug, "last": last_id, "lim": args.page},
            ))
            if not res:
                ledger.write(json.dumps({"work_slug": w_slug, "last_id": last_id, "rows": 0,
                                         "shard": f"s{shard_idx:05d}", "work_done": True}) + "\n")
                ledger.flush()
                break
            shard = f"s{shard_idx:05d}"
            tbl = pa.table({
                "chunk_id": [str(r[0]) for r in res],
                "father_slug": [f_slug] * len(res), "tradition": [tradition] * len(res),
                "category": [category] * len(res), "work_slug": [w_slug] * len(res),
                "work_title": [w_title] * len(res),
                "ref": [str(r[1]) if r[1] is not None else "" for r in res],
                "text": [str(r[2]) if r[2] is not None else "" for r in res],
            }, schema=schema)
            pq.write_table(tbl, out / f"chunks-{shard}.parquet")
            last_id = str(res[-1][0])
            extracted += len(res)
            ledger.write(json.dumps({"work_slug": w_slug, "last_id": last_id, "rows": len(res),
                                     "shard": shard, "work_done": False}) + "\n")
            ledger.flush()
            shard_idx += 1
            if extracted % 20000 < args.page:
                print(f"[extract] {extracted}/{total}", flush=True)

    ledger.close()
    manifest = {"graph": args.graph, "expected": total, "extracted": extracted,
                "parity": extracted == total, "shards": shard_idx}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"[extract] DONE {json.dumps(manifest)}", flush=True)
    return 0 if manifest["parity"] else 1


if __name__ == "__main__":
    sys.exit(main())
