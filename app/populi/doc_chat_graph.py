"""populi_doc_chat_langgraph
===========================

Grounded chat over **one** downloaded course document. The LLM sees only
excerpts retrieved from that single ``:LMSResource``'s ``:LMSChunk`` set — it
cannot pull from other documents, other courses, or its own weights for facts.

Graph:  retrieve ─▶ generate ─▶ END

  retrieve   If the local Qwen3-Embedding-8B (:8002) is resident, embed the
             question (4096-d, query-instruct) and KNN-search the chunk index,
             then filter to *this* resource under *this* student (belt: the
             match is anchored at the Student root). If the embedder is not
             resident (single-4090: it may be swapped out for the chat model),
             fall back to the document's leading chunks so the feature still
             answers small docs — flagged honestly as ``lexical`` grounding.
  generate   Answer strictly from the retrieved excerpts, with [#idx] citations;
             if the answer isn't in them, say so — never fabricate.

Student isolation (schema hard rule) holds two ways: the physical per-student
FalkorDB graph, and every query here starting from ``(:Student {email})``.
"""
from __future__ import annotations

import logging
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.populi.embed_materials import EMBED_DIM, embed_texts, embedder_ready
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

TOP_K = 6
KNN_FETCH = 80          # over-fetch, then filter to the one resource
FALLBACK_CHUNKS = 8     # embedder-down: leading chunks of the doc


class DocChatState(TypedDict):
    student_email: str
    file_id: str
    question: str
    doc_name: str
    passages: list        # [{idx, text, score}]
    grounding: str        # semantic | lexical | none
    answer: str
    error: Optional[str]


async def _retrieve(state: DocChatState, config) -> dict:
    email, fid = state["student_email"], state["file_id"]
    graph = get_student_graph(email)
    # Resolve the doc name (and prove the resource belongs to this student).
    meta = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid})
        RETURN r.name, coalesce(r.chunk_count,0)
        """, {"email": email, "fid": fid})
    if not meta.result_set:
        return {"passages": [], "grounding": "none", "doc_name": "",
                "error": "Document not found for this student."}
    doc_name = meta.result_set[0][0] or "this document"

    if await embedder_ready():
        try:
            qv = (await embed_texts([state["question"]], is_query=True))[0]
            res = graph.query(
                """
                CALL db.idx.vector.queryNodes('LMSChunk','embedding',$fetch, vecf32($qv))
                     YIELD node, score
                MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
                      -[:HAS_RESOURCE]->(:LMSResource {lms_id:$fid})-[:HAS_CHUNK]->(node)
                RETURN node.idx AS idx, node.text AS text, score
                ORDER BY score ASC LIMIT $k
                """,
                {"email": email, "fid": fid, "qv": qv, "fetch": KNN_FETCH, "k": TOP_K})
            passages = [{"idx": i, "text": t, "score": s} for i, t, s in res.result_set]
            if passages:
                return {"passages": passages, "grounding": "semantic", "doc_name": doc_name}
        except Exception as e:
            logger.warning("[doc chat] semantic retrieve failed, falling back: %s", e)

    # Fallback: leading chunks of this doc (works while the embedder is swapped out).
    res = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(:LMSResource {lms_id:$fid})-[:HAS_CHUNK]->(k:LMSChunk)
        RETURN k.idx AS idx, k.text AS text ORDER BY k.idx ASC LIMIT $n
        """, {"email": email, "fid": fid, "n": FALLBACK_CHUNKS})
    passages = [{"idx": i, "text": t, "score": None} for i, t in res.result_set]
    grounding = "lexical" if passages else "none"
    return {"passages": passages, "grounding": grounding, "doc_name": doc_name}


async def _generate(state: DocChatState, config) -> dict:
    from app.qwen import chat, QwenError
    passages = state.get("passages") or []
    if not passages:
        return {"answer": "I don't have this document's text embedded yet, so I "
                          "can't answer from it. Try re-syncing the course materials.",
                "grounding": state.get("grounding", "none")}
    context = "\n\n".join(f"[#{p['idx']}] {p['text']}" for p in passages)
    system = (
        f"You are Apostles, a study companion answering ONLY from excerpts of the "
        f"document \"{state.get('doc_name') or 'this document'}\". Use only the "
        f"numbered excerpts below — do not use outside knowledge. Cite the excerpts "
        f"you rely on as [#idx]. If the answer is not in the excerpts, say plainly "
        f"that this document doesn't cover it. Be concise and concrete.\n\n"
        f"EXCERPTS:\n{context}"
    )
    try:
        answer = await chat(
            [{"role": "system", "content": system},
             {"role": "user", "content": state["question"]}],
            max_tokens=700, temperature=0.2)
    except QwenError as e:
        logger.warning("[doc chat] generation LLM unavailable: %s", e)
        return {"answer": "", "error": "generation_model_down",
                "grounding": state.get("grounding")}
    return {"answer": (answer or "").strip(), "grounding": state.get("grounding")}


def build_graph():
    g = StateGraph(DocChatState)
    g.add_node("retrieve", _retrieve)
    g.add_node("generate", _generate)
    g.set_entry_point("retrieve")
    g.add_edge("retrieve", "generate")
    g.add_edge("generate", END)
    return g.compile()


async def run_doc_chat(student_email: str, file_id: str, question: str) -> dict:
    """Answer a question grounded strictly on one document. Returns
    ``{answer, passages, grounding, doc_name, error}``."""
    final = await build_graph().ainvoke(
        {"student_email": student_email, "file_id": file_id, "question": question,
         "doc_name": "", "passages": [], "grounding": "none", "answer": "", "error": None})
    return {
        "answer": final.get("answer", ""),
        "passages": [{"idx": p["idx"], "text": p["text"], "score": p.get("score")}
                     for p in (final.get("passages") or [])],
        "grounding": final.get("grounding", "none"),
        "doc_name": final.get("doc_name", ""),
        "embed_dim": EMBED_DIM,
        "error": final.get("error"),
    }
