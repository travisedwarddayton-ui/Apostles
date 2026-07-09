"""LogosLibrary — LangGraph that pulls a student's Logos library into their
own graph as citable :Resource nodes.

Topology:

    START → verify_connection → fetch_catalog → write_resources
          → project → finalize → END

  verify_connection  Load the student's Logos connection (Mongo). No
                     connection → fail-closed, ends with synced=0. Never
                     invents a session.
  fetch_catalog      Ask the connected Logos backend for the list of
                     resources the student OWNS (metadata only: title,
                     author, type, resource_id, deep-link). The backend is
                     pluggable (OAuth accounts API / headless app.logos.com
                     session). If no backend is wired yet, returns [] with
                     reason 'backend_not_configured' — it does NOT fabricate
                     a catalog.
  write_resources    MERGE one :Resource {source:'logos'} per owned book into
                     the student graph (idempotent). Metadata + Logos
                     deep-link only — never the licensed full text.
  project            Write the universal :LMSChunk projection per resource so
                     Barnabas finds them via semantic retrieval and can cite
                     "you own <title> — chapter N" and link into Logos.
  finalize           Stamp last_synced + resource_count on the connection.

LICENSING INVARIANT: we bring in the CATALOG (what the student owns) and, when
the backend supports it, the student's OWN notes/highlights. We never copy the
copyrighted body text of a Logos resource into our store. See
app/library/logos.py.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, TypedDict

from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.graph.agent_projection import ProjectionRecord, project_batch
from app.library import logos
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class LibState(TypedDict, total=False):
    student_email: str
    connection: dict[str, Any] | None
    catalog: list[dict[str, Any]]
    reason: str
    written: int
    projected: int
    synced: int


# ─── nodes ────────────────────────────────────────────────────────────────


async def verify_connection(state: LibState) -> LibState:
    email = state["student_email"]
    conn = await logos.get_connection(email)
    if not conn:
        logger.info("logos sync: %s not connected — fail-closed", email)
        return {"connection": None, "catalog": [], "reason": "not_connected",
                "synced": 0}
    return {"connection": conn}


async def fetch_catalog(state: LibState) -> LibState:
    """Pull the owned-resource catalog from the connected Logos backend.

    Dispatches on the connection's stored backend. Fail-closed: an
    unconfigured/unknown backend yields an empty catalog + a reason, never
    sample data.
    """
    if not state.get("connection"):
        return {"catalog": [], "reason": "not_connected"}
    try:
        from app.library.backends import fetch_owned_resources
    except Exception:
        return {"catalog": [], "reason": "backend_not_configured"}
    catalog, reason = await fetch_owned_resources(state["student_email"])
    logger.info("logos sync: %s fetched %d resources (%s)",
                state["student_email"], len(catalog), reason)
    return {"catalog": catalog, "reason": reason}


async def write_resources(state: LibState) -> LibState:
    email = state["student_email"]
    catalog = state.get("catalog") or []
    if not catalog:
        return {"written": 0}
    graph = get_student_graph(email)
    written = 0
    for r in catalog:
        rid = str(r.get("resource_id") or r.get("id") or "").strip()
        if not rid:
            continue
        graph.query(
            "MERGE (x:Resource {resource_id:$rid, student_email:$email}) "
            "SET x.source='logos', x.title=$title, x.author=$author, "
            "    x.resource_type=$rtype, x.url=$url, x.tradition=$tradition, "
            "    x.updated_at=$now",
            {"rid": rid, "email": email,
             "title": r.get("title") or "Untitled",
             "author": r.get("author") or "",
             "rtype": r.get("type") or "",
             "url": r.get("url") or "",
             "tradition": r.get("tradition") or "",
             "now": datetime.now(timezone.utc).isoformat()},
        )
        written += 1
    return {"written": written}


async def project(state: LibState) -> LibState:
    email = state["student_email"]
    catalog = state.get("catalog") or []
    if not catalog:
        return {"projected": 0}
    graph = get_student_graph(email)
    records: list[ProjectionRecord] = []
    for r in catalog:
        rid = str(r.get("resource_id") or r.get("id") or "").strip()
        if not rid:
            continue
        title = r.get("title") or "Untitled"
        author = r.get("author") or ""
        rtype = r.get("type") or "resource"
        text = (f"Library resource the student owns in Logos: \"{title}\""
                + (f" by {author}" if author else "")
                + f". Type: {rtype}. Barnabas may cite this and point the "
                  f"student to open it in their Logos library.")
        records.append(ProjectionRecord(
            source_kind="logos_resource", source_node_label="Resource",
            source_node_key_prop="resource_id", source_node_id=rid, text=text))
    n = await project_batch(graph, student_email=email, records=records)
    return {"projected": n}


async def finalize(state: LibState) -> LibState:
    email = state["student_email"]
    written = state.get("written", 0)
    if state.get("connection"):
        await logos.mark_synced(
            email, resource_count=written,
            when=datetime.now(timezone.utc).isoformat())
    return {"synced": written}


# ─── build ────────────────────────────────────────────────────────────────


def _build() -> StateGraph:
    g = StateGraph(LibState)
    g.add_node("verify_connection", verify_connection)
    g.add_node("fetch_catalog", fetch_catalog)
    g.add_node("write_resources", write_resources)
    g.add_node("project", project)
    g.add_node("finalize", finalize)

    g.add_edge(START, "verify_connection")

    def _has_conn(s: LibState) -> str:
        return "fetch_catalog" if s.get("connection") else "finalize"

    g.add_conditional_edges("verify_connection", _has_conn,
                            {"fetch_catalog": "fetch_catalog", "finalize": "finalize"})
    g.add_edge("fetch_catalog", "write_resources")
    g.add_edge("write_resources", "project")
    g.add_edge("project", "finalize")
    g.add_edge("finalize", END)
    return g


async def sync_approved(student_email: str,
                        resources: list[dict[str, Any]]) -> dict[str, Any]:
    """Write + project ONLY the student-approved resources into their library.

    Bypasses fetch_catalog: the catalog was already fetched at connect time and
    the student curated this subset. Metadata + projection now; full text is a
    separate flag-gated step. Idempotent (MERGE).
    """
    state: LibState = {"student_email": student_email, "catalog": resources}
    state.update(await write_resources(state))
    state.update(await project(state))
    return {"written": state.get("written", 0), "projected": state.get("projected", 0)}


async def run_logos_sync(student_email: str) -> dict[str, Any]:
    """Sync one student's Logos library. Idempotent + resumable (Mongo
    checkpointer, thread = the student email)."""
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri) as saver:
        app = _build().compile(checkpointer=saver)
        state = await app.ainvoke(
            {"student_email": student_email},
            config={"configurable": {"thread_id": f"logos:{student_email}"}},
        )
    return {"synced": state.get("synced", 0),
            "projected": state.get("projected", 0),
            "reason": state.get("reason")}
