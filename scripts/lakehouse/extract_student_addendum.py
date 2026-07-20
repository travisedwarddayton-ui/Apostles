"""G3 addendum: re-extract student chunks WITH resource addressing (source_rid =
coalesce(resource_id, id, lms_id) — the key knn.py's resource scope matches on)
plus the (src)-[:MENTIONS]->(LMSConcept) edges that power concept/assignment
scopes. Overwrites staging/Apostles/live_graphs/students_v2/ + mentions/.
"""
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from falkordb import FalkorDB

OUT = Path("/mnt/projects/Deathstar-Lakehouse/staging/Apostles/live_graphs")
PAGE = 5000


def rows(res):
    return res.result_set or []


def main():
    (OUT / "students_v2").mkdir(parents=True, exist_ok=True)
    (OUT / "mentions").mkdir(parents=True, exist_ok=True)
    db = FalkorDB(host="127.0.0.1", port=6391)
    students = sorted(g for g in db.list_graphs() if g.startswith("student_"))
    manifest = {}
    for name in students:
        g = db.select_graph(name)
        key = name.removeprefix("student_")
        total = rows(g.ro_query("MATCH (c:LMSChunk) RETURN count(c)"))[0][0]
        if total == 0:
            manifest[name] = {"chunks": 0, "mentions": 0}
            continue
        last, got, shard = -1, 0, 0
        while True:
            page = rows(g.ro_query(
                "MATCH (src)-[:HAS_CHUNK]->(ch:LMSChunk) WHERE id(ch) > $last "
                "OPTIONAL MATCH (co:LMSCourse)-[*1..3]->(src) "
                "RETURN id(ch), ch.idx, ch.text, labels(src)[0], "
                "coalesce(src.resource_id, src.id, src.lms_id), src.lms_id, src.title, co.lms_id "
                "ORDER BY id(ch) LIMIT $lim", {"last": last, "lim": PAGE}))
            if not page:
                break
            pq.write_table(pa.table({
                "chunk_id": [f"{key}:{r[0]}" for r in page],
                "student_key": [key] * len(page),
                "chunk_idx": [int(r[1] or 0) for r in page],
                "text": [str(r[2] or "") for r in page],
                "source_type": [str(r[3] or "") for r in page],
                "source_rid": [str(r[4] or "") for r in page],
                "source_lms_id": [str(r[5] or "") for r in page],
                "source_title": [str(r[6] or "") for r in page],
                "course_lms_id": [str(r[7] or "") for r in page],
            }), OUT / "students_v2" / f"{name}-s{shard:04d}.parquet")
            last, got, shard = page[-1][0], got + len(page), shard + 1
        men = rows(g.ro_query(
            "MATCH (src)-[:MENTIONS]->(kc:LMSConcept) "
            "RETURN coalesce(src.resource_id, src.id, src.lms_id), labels(src)[0], "
            "kc.name_key, kc.student_email"))
        if men:
            pq.write_table(pa.table({
                "student_key": [key] * len(men),
                "source_rid": [str(r[0] or "") for r in men],
                "source_type": [str(r[1] or "") for r in men],
                "concept_name_key": [str(r[2] or "") for r in men],
                "concept_student_email": [str(r[3] or "") for r in men],
            }), OUT / "mentions" / f"{name}.parquet")
        manifest[name] = {"chunks": got, "mentions": len(men), "parity": got == total}
    (OUT / "addendum_manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest))


if __name__ == "__main__":
    main()
