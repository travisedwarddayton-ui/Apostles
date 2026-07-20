"""G3 extraction: institution-corpus and student chunks from the LIVE FalkorDB
into lakehouse staging parquet (text + metadata; embeddings discarded — G2-style
re-embed follows once the GPU frees up).

Reaches the compose-internal FalkorDB through a socat proxy on 127.0.0.1:6391
(container `lakehouse-falkor-proxy`), read-only queries, paginated by internal
node id — gentle on the live instance. Resumable via per-graph ledger.

Skips: empty pre-seeded corpus graphs, `nyu_*` graphs (separate demo deployment),
canon graphs (already migrated in G1/G2).
"""
import json
import sys
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from falkordb import FalkorDB

OUT = Path("/mnt/projects/Deathstar-Lakehouse/staging/Apostles/live_graphs")
PAGE = 5000


def rows(res):
    return res.result_set or []


def extract_corpus(db, name: str, out_dir: Path, ledger):
    g = db.select_graph(name)
    total = rows(g.ro_query("MATCH (c:Chunk) RETURN count(c)"))[0][0]
    if total == 0:
        ledger.write(json.dumps({"graph": name, "rows": 0, "done": True}) + "\n")
        return 0
    inst = name.removeprefix("corpus_")
    last, got, shard = -1, 0, 0
    while True:
        page = rows(g.ro_query(
            "MATCH (m:Material)-[:HAS_CHUNK]->(c:Chunk) WHERE id(c) > $last "
            "RETURN id(c), m.content_hash, m.title, c.text, c.quality "
            "ORDER BY id(c) LIMIT $lim", {"last": last, "lim": PAGE}))
        if not page:
            break
        tbl = pa.table({
            "chunk_id": [f"{r[1]}:{r[0]}" for r in page],
            "institution_id": [inst] * len(page),
            "content_hash": [str(r[1]) for r in page],
            "material_title": [str(r[2] or "") for r in page],
            "text": [str(r[3] or "") for r in page],
            "quality": [str(r[4] or "") for r in page],
        })
        pq.write_table(tbl, out_dir / f"{name}-s{shard:04d}.parquet")
        last, got, shard = page[-1][0], got + len(page), shard + 1
    ledger.write(json.dumps({"graph": name, "rows": got, "done": True,
                             "parity": got == total, "expected": total}) + "\n")
    return got


def extract_student(db, name: str, out_dir: Path, ledger):
    g = db.select_graph(name)
    total = rows(g.ro_query("MATCH (c:LMSChunk) RETURN count(c)"))[0][0]
    if total == 0:
        ledger.write(json.dumps({"graph": name, "rows": 0, "done": True}) + "\n")
        return 0
    email_key = name.removeprefix("student_")
    last, got, shard = -1, 0, 0
    while True:
        page = rows(g.ro_query(
            "MATCH (src)-[:HAS_CHUNK]->(ch:LMSChunk) WHERE id(ch) > $last "
            "OPTIONAL MATCH (co:LMSCourse)-[*1..3]->(src) "
            "RETURN id(ch), ch.idx, ch.text, labels(src)[0], src.lms_id, src.title, co.lms_id "
            "ORDER BY id(ch) LIMIT $lim", {"last": last, "lim": PAGE}))
        if not page:
            break
        tbl = pa.table({
            "chunk_id": [f"{email_key}:{r[0]}" for r in page],
            "student_key": [email_key] * len(page),
            "chunk_idx": [int(r[1] or 0) for r in page],
            "text": [str(r[2] or "") for r in page],
            "source_type": [str(r[3] or "") for r in page],
            "source_id": [str(r[4] or "") for r in page],
            "source_title": [str(r[5] or "") for r in page],
            "course_lms_id": [str(r[6] or "") for r in page],
        })
        pq.write_table(tbl, out_dir / f"{name}-s{shard:04d}.parquet")
        last, got, shard = page[-1][0], got + len(page), shard + 1
    ledger.write(json.dumps({"graph": name, "rows": got, "done": True,
                             "parity": got == total, "expected": total}) + "\n")
    return got


def main():
    (OUT / "corpus").mkdir(parents=True, exist_ok=True)
    (OUT / "students").mkdir(parents=True, exist_ok=True)
    ledger_path = OUT / "ledger.jsonl"
    done = set()
    if ledger_path.exists():
        with open(ledger_path) as f:
            done = {json.loads(l)["graph"] for l in f if l.strip()}
    ledger = open(ledger_path, "a")

    db = FalkorDB(host="127.0.0.1", port=6391)
    graphs = [g for g in db.list_graphs()]
    corpus = sorted(g for g in graphs if g.startswith("corpus_"))
    students = sorted(g for g in graphs if g.startswith("student_"))
    skipped = [g for g in graphs if g not in corpus and g not in students]
    print(f"[g3] corpus={len(corpus)} students={len(students)} skipped={skipped}", flush=True)

    t0, total = time.time(), 0
    for i, name in enumerate(corpus):
        if name in done:
            continue
        total += extract_corpus(db, name, OUT / "corpus", ledger)
        if i % 50 == 0:
            print(f"[g3] corpus {i}/{len(corpus)} rows={total} ({time.time()-t0:.0f}s)", flush=True)
    for name in students:
        if name in done:
            continue
        total += extract_student(db, name, OUT / "students", ledger)
    ledger.close()

    with open(ledger_path) as f:
        entries = [json.loads(l) for l in f if l.strip()]
    bad = [e for e in entries if e.get("parity") is False]
    manifest = {"graphs": len(entries), "rows": sum(e["rows"] for e in entries),
                "parity_failures": [e["graph"] for e in bad]}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"[g3] DONE {json.dumps(manifest)}", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
