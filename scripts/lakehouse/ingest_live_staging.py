"""Load G3 staging (corpus + students_v2 + mentions) into lance/Apostles tables.

Embeddings are left NULL for now — the G3-embed pass fills them once the GPU
frees up (canon first). FTS + scalar indexes are built immediately so lexical
retrieval works from the moment the read-path flag flips.
"""
import json
from pathlib import Path

import lancedb
import pyarrow as pa
import pyarrow.parquet as pq

LAKE = Path("/mnt/projects/Deathstar-Lakehouse/lance/Apostles")
STG = Path("/mnt/projects/Deathstar-Lakehouse/staging/Apostles/live_graphs")
DIM = 2048


def load(db, name: str, files, schema: pa.schema, key: str, fts_col: str | None, scalars):
    tables = set(db.table_names() if hasattr(db, "table_names") else db.list_tables().tables)
    tbl = db.open_table(name) if name in tables else db.create_table(name, schema=schema)
    total = 0
    items = list(files)
    if items and not isinstance(items[0], pa.Table):
        items = sorted(items)
    for f in items:
        t = f if isinstance(f, pa.Table) else pq.read_table(f)
        for col in schema.names:
            if col not in t.column_names:
                t = t.append_column(col, pa.nulls(len(t), schema.field(col).type))
        t = t.select(schema.names).cast(schema)
        tbl.merge_insert(key).when_matched_update_all().when_not_matched_insert_all().execute(t)
        total += len(t)
    if fts_col:
        try:
            from lancedb.index import FTS
            tbl.create_index(fts_col, config=FTS(), replace=True)
        except Exception as e:
            print(f"[ingest:{name}] fts index: {e}")
    for col in scalars:
        try:
            tbl.create_scalar_index(col, replace=True)
        except Exception as e:
            print(f"[ingest:{name}] scalar {col}: {e}")
    return {"table": name, "rows_loaded": total, "count": tbl.count_rows()}


def main():
    db = lancedb.connect(LAKE)
    emb = pa.field("embedding", pa.list_(pa.float16(), DIM))
    out = []
    out.append(load(db, "corpus_chunks", STG.glob("corpus/*.parquet"), pa.schema([
        ("chunk_id", pa.string()), ("institution_id", pa.string()), ("content_hash", pa.string()),
        ("material_title", pa.string()), ("text", pa.string()), ("quality", pa.string()), emb,
    ]), "chunk_id", "text", ["institution_id", "content_hash"]))
    # Belt-and-suspenders: stamp each student row with its institution (from the
    # Mongo registry export — data-driven, never hardcoded). Sanitised email is
    # the join key, matching FalkorDB's graph-name sanitisation.
    inst_map = {}
    map_file = STG.parent / "student_institutions.json"
    if map_file.exists():
        import re
        for s in json.loads(map_file.read_text()):
            key = re.sub(r"[^a-zA-Z0-9]", "_", s.get("email", ""))
            inst_map[key] = (s.get("institution_id") or "").replace(":", "_").replace(".", "_")

    def with_institution(t: pa.Table) -> pa.Table:
        vals = [inst_map.get(k, "") for k in t.column("student_key").to_pylist()]
        return t.append_column("institution_id", pa.array(vals, pa.string()))

    if "student_chunks" in set(db.list_tables().tables):
        db.drop_table("student_chunks")  # re-key with institution stamp
    out.append(load(db, "student_chunks",
                    [with_institution(pq.read_table(f)) for f in sorted(STG.glob("students_v2/*.parquet"))],
                    pa.schema([
                        ("chunk_id", pa.string()), ("student_key", pa.string()),
                        ("institution_id", pa.string()), ("chunk_idx", pa.int64()),
                        ("text", pa.string()), ("source_type", pa.string()),
                        ("source_rid", pa.string()), ("source_lms_id", pa.string()),
                        ("source_title", pa.string()), ("course_lms_id", pa.string()), emb,
                    ]), "chunk_id", "text", ["student_key", "institution_id", "course_lms_id", "source_rid"]))
    # mention_id is the composite merge key — (student, source, concept) triples are
    # unique; merging on source_rid alone would collapse a source's concepts.
    def with_mention_id(t: pa.Table) -> pa.Table:
        ids = [f"{s}:{r}:{c}" for s, r, c in zip(
            t.column("student_key").to_pylist(),
            t.column("source_rid").to_pylist(),
            t.column("concept_name_key").to_pylist())]
        return t.append_column("mention_id", pa.array(ids, pa.string()))

    if "student_mentions" in set(db.list_tables().tables):
        db.drop_table("student_mentions")  # re-key from staging (idempotent rebuild)
    out.append(load(db, "student_mentions",
                    [with_mention_id(pq.read_table(f)) for f in STG.glob("mentions/*.parquet")],
                    pa.schema([
                        ("mention_id", pa.string()), ("student_key", pa.string()),
                        ("source_rid", pa.string()), ("source_type", pa.string()),
                        ("concept_name_key", pa.string()), ("concept_student_email", pa.string()),
                    ]), "mention_id", None, ["student_key", "concept_name_key"]))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
