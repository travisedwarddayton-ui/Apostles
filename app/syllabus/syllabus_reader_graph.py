"""SyllabusReader LangGraph — composes one syllabus's reader payload.

The v5 syllabus thread opens a viewer + chat panel. The viewer needs:
  • Resource meta (title, course, file_type, url)
  • The reassembled extracted text (when chunks exist) OR a render-mode
    hint for the frontend to iframe the PDF directly
  • A chunk count so the UI can show "N indexed passages"

Chat retrieval lives in the existing POST /api/syllabus/{rid}/chat
endpoint — that one's per-message and not graph-shaped. This graph
backs the GET /text path so re-opening a syllabus inside a session
returns the same reassembled text without re-running the dedup pass.

Keyed by (student_email, resource_id). Read-only.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.falkordb_helpers import first_dict
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class SyllabusReaderState(TypedDict, total=False):
    student_email: str
    resource_id: str
    meta: Optional[dict]
    chunks: list[str]
    full_text: str
    render_mode: str
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _join_chunks_dedupe_overlap(chunks: list[str], overlap: int = 150) -> str:
    """Reassemble chunks while stripping the sliding-window overlap
    added by the material extractor. Lifted verbatim from
    app/api/syllabus.py so the graph and the legacy endpoint produce
    identical text."""
    if not chunks: return ""
    parts = [chunks[0]]
    for i in range(1, len(chunks)):
        prev = parts[-1]
        cur = chunks[i]
        cap = min(overlap, len(prev), len(cur))
        match = 0
        for k in range(cap, 0, -1):
            if prev[-k:] == cur[:k]:
                match = k
                break
        parts.append(cur[match:])
    return "".join(parts)


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_meta(state: SyllabusReaderState) -> dict:
    email = state["student_email"]
    rid = state["resource_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})
        WHERE coalesce(r.resource_id, r.id) = $rid
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                      -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r)
        RETURN r.title, r.summary, r.url,
               coalesce(r.resource_type, r.type) AS file_type,
               coalesce(r.material_kind, r.kind) AS kind,
               c.title, c.code
        LIMIT 1
        """,
        {"email": email, "rid": rid},
    )
    meta = first_dict(res)
    if not meta:
        # LMSAssignment fallback — same shape as the inline endpoint.
        res = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                          -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(a)
            OPTIONAL MATCH (c2:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
            RETURN a.title, a.summary, a.html_url,
                   'assignment' AS file_type, 'assignment' AS kind,
                   coalesce(c.title, c2.title), coalesce(c.code, c2.code)
            LIMIT 1
            """,
            {"email": email, "rid": rid},
        )
        meta = first_dict(res)
    return {"meta": meta, "trace": _trace("load_meta", "found" if meta else "404")}


async def load_chunks(state: SyllabusReaderState) -> dict:
    if not state.get("meta"): return {"chunks": []}
    email = state["student_email"]
    rid = state["resource_id"]
    graph = get_student_graph(email)
    out: list[str] = []
    # LMSResource first
    try:
        r = graph.query(
            """
            MATCH (r:LMSResource {student_email: $email})-[:HAS_CHUNK]->(ch:LMSChunk)
            WHERE coalesce(r.resource_id, r.id) = $rid
            RETURN ch.text, ch.position
            ORDER BY ch.position ASC
            """,
            {"email": email, "rid": rid},
        )
        out = [(row[0] or "") for row in r.result_set]
    except Exception as e:
        logger.debug("syllabus chunks (resource): %s", e)
    # LMSAssignment fallback (a few legacy items chunked under that label)
    if not out:
        try:
            r = graph.query(
                """
                MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
                      -[:HAS_CHUNK]->(ch:LMSChunk)
                RETURN ch.text, ch.position
                ORDER BY ch.position ASC
                """,
                {"email": email, "rid": rid},
            )
            out = [(row[0] or "") for row in r.result_set]
        except Exception as e:
            logger.debug("syllabus chunks (assignment): %s", e)
    return {"chunks": out,
            "trace": _trace("load_chunks", f"{len(out)} chunks")}


async def assemble(state: SyllabusReaderState) -> dict:
    full_text = _join_chunks_dedupe_overlap(state.get("chunks") or [])
    meta = state.get("meta") or {}
    url = (meta.get("url") or "")
    file_type = (meta.get("file_type") or "").lower()
    url_lower = url.lower()
    if full_text:
        render_mode = "text"
    elif url_lower.endswith(".pdf") or file_type == "pdf":
        render_mode = "pdf"
    elif "docs.google.com/document" in url_lower or "docs.google.com/presentation" in url_lower:
        render_mode = "gdoc"
    elif url:
        render_mode = "external"
    else:
        render_mode = "empty"
    return {
        "full_text": full_text,
        "render_mode": render_mode,
        "trace": _trace("assemble", f"mode={render_mode} chars={len(full_text)}"),
    }


async def emit(state: SyllabusReaderState) -> dict:
    meta = state.get("meta")
    if not meta:
        return {"payload": None, "trace": _trace("emit", "404")}
    rid = state["resource_id"]
    render_mode = state.get("render_mode", "empty")
    full_text = state.get("full_text", "")
    return {
        "payload": {
            "ok": True,
            "title": meta.get("title"),
            "summary": meta.get("summary"),
            "course_title": meta.get("course_title") or meta.get("c.title"),
            "course_code":  meta.get("course_code")  or meta.get("c.code"),
            "file_type": meta.get("file_type"),
            "kind": meta.get("kind"),
            "external_url": meta.get("url") or "",
            "render_mode": render_mode,
            "file_url": f"/api/syllabus/{rid}/file" if render_mode == "pdf" else None,
            "text": full_text,
            "chunk_count": len(state.get("chunks") or []),
            "char_count": len(full_text),
        },
        "trace": _trace("emit", "ok"),
    }


def build_syllabus_reader_graph(checkpointer=None):
    g = StateGraph(SyllabusReaderState)
    g.add_node("load_meta",   load_meta)
    g.add_node("load_chunks", load_chunks)
    g.add_node("assemble",    assemble)
    g.add_node("emit",        emit)
    g.add_edge(START, "load_meta")
    g.add_edge("load_meta",   "load_chunks")
    g.add_edge("load_chunks", "assemble")
    g.add_edge("assemble",    "emit")
    g.add_edge("emit",        END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_syllabus_reader(student_email: str, resource_id: str) -> dict | None:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_syllabus_reader_graph(cp)
        config = {
            "configurable": {"thread_id": f"syllabus-{student_email}-{resource_id}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "resource_id": resource_id,
            "trace": [],
        }, config=config)
    return out.get("payload")
