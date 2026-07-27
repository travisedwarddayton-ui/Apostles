"""The single lakehouse retrieval choke point (G4 read path).

Replaces, behind ``settings.lakehouse_retrieval``:
  - graph/knn.py retrieve()            -> student_retrieve()  (same row shape + mode)
  - patristics/schema.py semantic/keyword_search -> canon_search() (same row shape)

Every query is scoped; there is NO unscoped path:
  CanonScope   — physical isolation: only the named confessions' tables are opened.
  CorpusScope  — institution corpus gated by entitled content hashes; empty
                 entitlement returns [] (fail closed), never the whole corpus.
  Student scopes — every predicate starts from student_key (belt; the per-student
                 row stamp is the suspenders).

Mode mirrors graph/knn.py: semantic needs the local embedder resident; otherwise
lexical FTS. The chat path never triggers a GPU swap. Embeddings may be NULL
mid-migration — a failed/empty vector search falls through to lexical.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx
import numpy as np

from app.lakehouse.config import (CANON_AUTHORITY_CATS, CANON_DIM, CANON_TABLES,
                                  EMBED_MODEL, EMBED_URL, QUERY_INSTRUCT)
from app.lakehouse.store import open_table, table_exists

logger = logging.getLogger(__name__)

# FalkorDB canon graph name -> confession key (compat with graph_name= callers).
GRAPH_TO_CONFESSION = {f"{k}_data": k for k in CANON_TABLES}


@dataclass
class CanonScope:
    confessions: list


@dataclass
class CorpusScope:
    institution_id: str
    entitled_hashes: list = field(default_factory=list)


def _sq(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _in(values) -> str:
    return "(" + ",".join(_sq(v) for v in values) + ")"


async def _query_vec(query: str) -> list | None:
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            r = await c.post(EMBED_URL, json={"model": EMBED_MODEL,
                                              "input": [QUERY_INSTRUCT + query]})
            r.raise_for_status()
            v = np.array(r.json()["data"][0]["embedding"], dtype=np.float32)[:CANON_DIM]
            n = float(np.linalg.norm(v))
            return (v / n).tolist() if n else None
    except Exception:
        return None


def _search(table_name: str, query: str, vec, pred: str, k: int,
            lexical: str = "fts") -> tuple[list, str]:
    """One table, semantic-then-lexical. ``lexical`` picks the fallback scorer:
    'fts' (BM25 — canon, matches the RediSearch path it replaces) or 'scan'
    (FalkorDB CONTAINS-parity — student/corpus scopes only)."""
    tbl = open_table(table_name)
    if vec is not None:
        try:
            q = tbl.search(vec).metric("cosine")
            if pred:
                q = q.where(pred, prefilter=True)
            hits = q.limit(k).to_list()
            if hits:
                return hits, "semantic"
        except Exception as e:
            logger.debug("lakehouse semantic failed on %s: %s", table_name, e)
    try:
        if lexical == "scan":
            return _lex_scan(table_name, query, pred, k), "lexical"
        q = tbl.search(query, query_type="fts")
        if pred:
            q = q.where(pred, prefilter=True)
        return q.limit(k).to_list(), "lexical"
    except Exception as e:
        logger.warning("lakehouse lexical failed on %s: %s", table_name, e)
        return [], "none"


def _score(h: dict) -> float:
    return 1.0 - h["_distance"] if "_distance" in h else float(h.get("_score", 0.0))


def _lex_scan(table_name: str, query: str, pred: str, k: int) -> list:
    """FalkorDB-parity lexical scoring (graph/knn.py _LEX_SCORE: unigrams + 3×bigrams,
    CONTAINS semantics) over a scope-filtered scan. Only for student/corpus scopes,
    which are small by construction — NEVER the canon (637k rows; canon keeps FTS,
    matching the RediSearch full-text path it replaces)."""
    from app.graph.knn import _terms
    uni, bi = _terms(query)
    if not uni:
        return []
    tbl = open_table(table_name)
    q = tbl.search().where(pred) if pred else tbl.search()
    rows = q.limit(100_000).to_list()
    scored = []
    for r in rows:
        lt = (r.get("text") or "").lower()
        s = sum(1 for t in uni if t in lt) + 3 * sum(1 for b in bi if b in lt)
        if s > 0:
            r["_score"] = float(s)
            scored.append(r)
    scored.sort(key=lambda r: r["_score"], reverse=True)
    return scored[:k]


# ── canon (patristics/schema.py shape) ──────────────────────────────────────
def _canon_tables(graph_name: str | None = None,
                  graph_names: list | None = None) -> list[str]:
    """The canon tables a source names, in order, deduped, existing ones only.

    A source may span more than one table: the confessional lens is a
    ``tradition`` value, and the same tradition's voices can live in several
    physical corpora (Catholic = the Fathers in ``canon_patristic`` PLUS the
    Summa in ``canon_western``). Entitlement stays physical — a table absent
    from this list is never opened."""
    names = ([graph_name] if graph_name else []) + list(graph_names or [])
    if not names:
        names = ["patristic_data"]
    out: list[str] = []
    for n in names:
        key = GRAPH_TO_CONFESSION.get(n)
        if key is None:
            continue
        t = CANON_TABLES[key]
        if t not in out and table_exists(t):
            out.append(t)
    return out


def _canon_pred(category: str | None = None, traditions: list | None = None) -> str:
    """The row predicate behind a Coach checkbox.

    Two independent dials, both stamped on every canon row:
      * ``traditions`` — WHOSE voice (the confessional lens). Absent → any.
      * ``category``  — WHICH shelf. Absent → the AUTHORITY shelves only, so a
        tradition lens can never answer in the voice of modern scholarship or of
        the sources the Fathers argued against. This mirrors ``_cat_where`` in
        patristics/schema.py; the two paths must agree or the same checkbox means
        different things depending on which store is serving."""
    parts = []
    if traditions:
        parts.append(f"tradition IN {_in(traditions)}")
    if category:
        parts.append(f"category = {_sq(category)}")
    else:
        parts.append(f"(category IS NULL OR category IN {_in(CANON_AUTHORITY_CATS)})")
    return " AND ".join(parts)


def canon_available(graph_name: str | None = None,
                    graph_names: list | None = None) -> bool:
    return bool(_canon_tables(graph_name, graph_names))


def canon_count(graph_name: str | None = None, graph_names: list | None = None,
                category: str | None = None, traditions: list | None = None) -> int:
    """Rows actually behind a source's predicate. This is the readiness probe for
    the lakehouse path: a checkbox is offered only when there is something for it
    to retrieve, so a box can never be tickable and empty. Fail-closed — a probe
    that raises counts as zero."""
    pred = _canon_pred(category, traditions)
    total = 0
    for name in _canon_tables(graph_name, graph_names):
        try:
            total += int(open_table(name).count_rows(pred))
        except Exception as e:
            logger.warning("lakehouse canon_count(%s) failed: %s", name, e)
    return total


def _canon_rows(hits: list) -> list[dict]:
    out = []
    for h in hits:
        fa, wk = h.get("father_slug", ""), h.get("work_title", "")
        mat = f"{fa}, {wk}" if (fa and wk) else (fa or wk or "Patristics")
        out.append({"text": h.get("text", ""), "material": mat, "course": "Patristics",
                    "ref": h.get("ref", ""), "score": _score(h), "father": fa,
                    "work": wk, "kind": "patristic"})
    out.sort(key=lambda r: r["score"], reverse=True)
    return out


def canon_search_sync(query: str, k: int = 6, graph_name: str | None = None,
                      category: str | None = None, traditions: list | None = None,
                      graph_names: list | None = None) -> list[dict]:
    """Lexical-only canon search for sync callers (keyword_search)."""
    tables = _canon_tables(graph_name, graph_names)
    if not tables:
        return []
    pred = _canon_pred(category, traditions)
    out = []
    for name in tables:
        hits, _ = _search(name, query, None, pred, k)
        out.extend(_canon_rows(hits))
    out.sort(key=lambda r: r["score"], reverse=True)
    return out[:k]

async def canon_search(query: str, k: int = 6, graph_name: str | None = None,
                       confessions: list | None = None,
                       category: str | None = None, traditions: list | None = None,
                       graph_names: list | None = None) -> list[dict]:
    if confessions:
        tables = [CANON_TABLES[c] for c in confessions if c in CANON_TABLES]
        tables = [t for t in tables if table_exists(t)]
    else:
        tables = _canon_tables(graph_name, graph_names)
    if not tables:
        return []
    pred = _canon_pred(category, traditions)
    vec = await _query_vec(query)
    out = []
    for name in tables:
        hits, _mode = _search(name, query, vec, pred, k)
        out.extend(_canon_rows(hits))
    out.sort(key=lambda r: r["score"], reverse=True)
    return out[:k]


# ── corpus (entitlement-gated) ──────────────────────────────────────────────
async def corpus_search(scope: CorpusScope, query: str, k: int = 8) -> tuple[list[dict], str]:
    if not scope.entitled_hashes or not table_exists("corpus_chunks"):
        return [], "closed"
    pred = (f"institution_id = {_sq(scope.institution_id)} "
            f"AND content_hash IN {_in(scope.entitled_hashes)}")
    vec = await _query_vec(query)
    hits, mode = _search("corpus_chunks", query, vec, pred, k, lexical="scan")
    rows = [{"id": h["chunk_id"], "text": h.get("text", ""),
             "title": h.get("material_title", ""), "source": "Material",
             "course_code": None, "score": _score(h)} for h in hits]
    return rows, mode


# ── student chunks (graph/knn.py shape + scope precedence) ──────────────────
def _mention_rids(student_key: str, *, concept_keys=None, source_rid=None) -> list:
    if not table_exists("student_mentions"):
        return []
    tbl = open_table("student_mentions")
    pred = f"student_key = {_sq(student_key)}"
    if concept_keys:
        pred += f" AND concept_name_key IN {_in(concept_keys)}"
    if source_rid:
        pred += f" AND source_rid = {_sq(source_rid)}"
    try:
        rows = tbl.search().where(pred).limit(4096).to_list()
    except Exception:
        return []
    return rows


async def student_retrieve(student_key: str, *, query_text: str, k: int = 8,
                           course_lms_id=None, assignment_lms_id=None,
                           resource_id=None, concept_name_key=None,
                           student_email=None, institution_id=None) -> tuple[list[dict], str]:
    if not student_key or not table_exists("student_chunks"):
        return [], "none"
    base = f"student_key = {_sq(student_key)}"
    if institution_id:  # composite belt: (student AND institution) when the caller knows it
        base += f" AND institution_id = {_sq(institution_id)}"

    if assignment_lms_id:
        own = f"(source_rid = {_sq(assignment_lms_id)} OR source_lms_id = {_sq(assignment_lms_id)})"
        concepts = {m["concept_name_key"] for m in
                    _mention_rids(student_key, source_rid=assignment_lms_id)}
        bridge = {m["source_rid"] for m in
                  _mention_rids(student_key, concept_keys=list(concepts))} - {assignment_lms_id} \
            if concepts else set()
        pred = f"{base} AND ({own}" + (f" OR source_rid IN {_in(bridge)}" if bridge else "") + ")"
    elif resource_id:
        pred = (f"{base} AND (source_rid = {_sq(resource_id)} "
                f"OR source_lms_id = {_sq(resource_id)})")
    elif concept_name_key:
        rids = {m["source_rid"] for m in _mention_rids(student_key, concept_keys=[concept_name_key])
                if not student_email or m.get("concept_student_email") in (student_email, "", None)}
        if not rids:
            return [], "none"
        pred = f"{base} AND source_rid IN {_in(rids)}"
    elif course_lms_id:
        pred = f"{base} AND course_lms_id = {_sq(course_lms_id)}"
    else:
        pred = base

    vec = await _query_vec(query_text)
    hits, mode = _search("student_chunks", query_text, vec, pred, k, lexical="scan")
    rows = [{"id": h["chunk_id"], "text": h.get("text", ""),
             "title": h.get("source_title", ""), "source": h.get("source_type", ""),
             "course_code": h.get("course_lms_id") or None, "score": _score(h)}
            for h in hits]
    return rows, (mode if rows else "none")
