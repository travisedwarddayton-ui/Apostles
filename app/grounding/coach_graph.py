"""Configurable Coach grounding — a LangGraph.

The student controls which reference material the Coach may use (checkboxes → a
saved source selection). This graph reads the ACTIVE sources (institution-available
∩ student-enabled, app.grounding.institution) and grounds the answer in exactly
those pools — nothing more. Uncheck the Eastern Fathers and that corpus vanishes
from retrieval, the prompt, and the citations; no code branch per denomination.

Flow (genuine generate → evaluate → refine, per the patristic-lens contract):

    resolve_sources → retrieve → assemble → ┬─(no grounding)→ abstain → END
                                            └─(grounded)────→ generate → judge ─┐
                        END ←(faithful/unverified)──────────────────────────────┤
             prep_retry → generate  ←(unfaithful, 1st time)──────────────────────┤
                        downgrade → END  ←(unfaithful, after retry)──────────────┘

Retrieval is lexical for the student's own coursework and keyword/semantic for the
shared corpora (app.patristics.schema.semantic_search(graph_name=...)); the N9
LLM-judge (app.patristics.coach_grounding.judge_faithfulness) gates every answer.
"""
from __future__ import annotations

import logging
import re
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts
from app.qwen import chat_json as qwen_chat_json, QwenError
from app.patristics.schema import semantic_search
from app.patristics.context import HEADER as PATRISTIC_HEADER
from app.patristics.coach_grounding import judge_faithfulness
from app.homework.paper_grounding import cite_label

logger = logging.getLogger(__name__)

CORPUS_K = 4


class CoachState(TypedDict, total=False):
    # inputs
    email: str
    question: str
    history: list[dict]
    top_k: int
    # resolved config
    sources: list[dict]            # [{key,label,kind,graph_name,tradition}]
    # retrieval
    student_context: str
    student_citations: list[dict]
    corpus_context: str
    corpus_citations: list[dict]
    context_blocks: str
    citations: list[dict]
    agency: str
    # generation / gate
    retried: bool
    retry_extra: str
    answer: str
    verdict: dict
    # output
    result: dict


# ── nodes ─────────────────────────────────────────────────────────────────────

async def resolve_sources(state: CoachState) -> dict:
    from app.grounding.institution import active_sources_for
    active = await active_sources_for(state["email"])
    return {"sources": [
        {"key": s.key, "label": s.label, "kind": s.kind,
         "graph_name": s.graph_name, "tradition": s.tradition}
        for s in active
    ]}


def _score_lexical(question: str, chunks: list[dict], top_k: int) -> list[dict]:
    terms = re.findall(r"[a-z]{3,}", question.lower())
    scored = [{**dict(c),
               "score": float(sum((c.get("text") or "").lower().count(t) for t in terms))}
              for c in chunks]
    scored.sort(key=lambda x: x["score"], reverse=True)
    top = [t for t in scored[:top_k] if t["score"] > 0] or scored[:top_k]
    return top


async def retrieve(state: CoachState) -> dict:
    """Fan retrieval out over ONLY the active sources."""
    email, question = state["email"], state["question"]
    top_k = int(state.get("top_k") or 8)
    src_keys = {s["key"] for s in state.get("sources", [])}

    student_context, student_citations = "", []
    corpus_blocks: list[str] = []
    corpus_citations: list[dict] = []

    for s in state.get("sources", []):
        if s["kind"] == "coursework":
            graph = get_student_graph(email)
            chunks = rows_to_dicts(graph.query(
                """
                MATCH (m)-[:HAS_CHUNK]->(c:LMSChunk {student_email: $email})
                WHERE m:LMSResource OR m:LMSAssignment
                RETURN c.id AS id, c.text AS text,
                       coalesce(m.title, m.name) AS material_title, labels(m)[0] AS source
                LIMIT 5000
                """, {"email": email}))
            if not chunks:
                continue
            top = _score_lexical(question, chunks, top_k)
            student_citations = [{
                "chunk_id": t["id"], "material_title": t["material_title"],
                "source": "coursework", "source_key": "coursework",
                "score": round(t["score"], 4), "preview": (t["text"] or "")[:200],
            } for t in top]
            student_context = "\n\n".join(
                f"[Source: {t['material_title']}]\n{t['text']}" for t in top)

        elif s["kind"] == "corpus" and s.get("graph_name"):
            try:
                passages = await semantic_search(question, k=CORPUS_K, graph_name=s["graph_name"])
            except Exception as e:  # additive + fail-open — a corpus outage never blocks
                logger.warning("[coach] corpus %s retrieval failed: %s", s["key"], e)
                passages = []
            if not passages:
                continue
            header = (PATRISTIC_HEADER if s["key"] == "patristic_eastern"
                      else f"SHARED REFERENCE — {s['label']} (cite any you use with the "
                           f"exact label shown, and NEVER invent a source, work, or quotation):")
            lines = [header]
            for p in passages:
                lines.append(f"\n(cite in text as: {cite_label(p)})\n{(p.get('text') or '').strip()}")
            corpus_blocks.append("\n".join(lines))
            corpus_citations.extend({
                "chunk_id": p.get("ref") or "",
                "material_title": cite_label(p),
                "source": s["key"], "source_key": s["key"],
                "tradition": s.get("tradition"),
                "score": round(float(p.get("score") or 0.0), 4),
                "preview": (p.get("text") or "")[:200],
            } for p in passages)

    corpus_context = "\n\n".join(corpus_blocks)
    context_blocks = "\n\n".join(b for b in (student_context, corpus_context) if b)
    return {
        "student_context": student_context,
        "student_citations": student_citations,
        "corpus_context": corpus_context,
        "corpus_citations": corpus_citations,
        "context_blocks": context_blocks,
        "citations": student_citations + corpus_citations,
    }


async def assemble(state: CoachState) -> dict:
    """Agency block (the student's North Star) — grounds tone, not facts."""
    from app.api.coach import _agency_block   # lazy: avoid import cycle
    try:
        agency = _agency_block(state["email"])
    except Exception:
        agency = ""
    return {"agency": agency}


def route_after_assemble(state: CoachState) -> str:
    return "generate" if state.get("context_blocks") else "abstain"


async def abstain(state: CoachState) -> dict:
    """Real abstention (N12) — nothing grounds, so we say so instead of inventing."""
    return {"result": {
        "ok": True,
        "answer": ("None of your enabled sources have material that speaks to this "
                   "yet — rather than guess, I'd point you to sync your courses, ask "
                   "about a topic they cover, or enable more reference sources."),
        "citations": [], "grounded": False, "abstained": True,
        "sources_used": [s["key"] for s in state.get("sources", [])],
        "faithfulness": {"verdict": "abstained", "unsupported": []},
    }}


def _system_prompt(sources: list[dict]) -> str:
    names = ", ".join(s["label"] for s in sources) or "the retrieved context"
    return (
        "You are a study coach for a college theology student.  Ground your answer "
        f"ONLY in the retrieved context below, which is drawn from: {names}.  NEVER "
        "invent a fact, quotation, Father, work, or citation not present in the "
        "context.  Be pedagogical: explain the idea, then a concrete example, and "
        "connect it across the student's courses when the context supports it.  When "
        "you cite, name the source by its title/label exactly as shown.  If different "
        "sources frame an idea differently, present that as complementary "
        "granularity where they agree and note honestly where they genuinely differ "
        "— never flatten one into the other.  If the context only partially covers "
        "the question, answer what it supports and say plainly what's missing.\n\n"
        "Output ONLY a JSON object with key \"answer\" (string).  No reasoning, no "
        "preamble, no code fences."
    )


def _messages(state: CoachState, extra: str = "") -> list[dict]:
    payload = (f"Retrieved context:\n---\n{state['context_blocks']}\n---\n"
               f"{state.get('agency') or ''}\n"
               f"Student question: {state['question']}\n{extra}\n"
               f"Respond with ONLY a JSON object: {{\"answer\": \"...\"}}")
    msgs = [{"role": "system", "content": _system_prompt(state.get("sources", []))}]
    for h in (state.get("history") or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": payload})
    return msgs


async def generate(state: CoachState) -> dict:
    try:
        bundle = await qwen_chat_json(
            _messages(state, state.get("retry_extra", "")),
            max_tokens=1500, temperature=0.3)
    except QwenError as e:
        # surface as a downgrade rather than raising through the graph
        return {"answer": "", "verdict": {"verdict": "unverified",
                "unsupported": [], "reason": f"qwen unavailable: {e}"}}
    answer = ((bundle.get("answer") if isinstance(bundle, dict) else "") or "").strip()
    return {"answer": answer}


async def judge(state: CoachState) -> dict:
    verdict = await judge_faithfulness(state.get("answer", ""), state["context_blocks"])
    return {"verdict": verdict}


def route_after_judge(state: CoachState) -> str:
    verdict = state.get("verdict", {})
    if verdict.get("verdict") != "unfaithful":
        return "finalize"                       # faithful or unverified → keep answer
    return "prep_retry" if not state.get("retried") else "downgrade"


def prep_retry(state: CoachState) -> dict:
    drop = "; ".join(state.get("verdict", {}).get("unsupported") or []) \
        or "any claim not supported by the context"
    return {"retried": True, "retry_extra": (
        f"\nYour previous draft asserted unsupported claims ({drop}). Rewrite "
        f"grounding EVERY claim strictly in the context; drop anything you cannot support.")}


def finalize(state: CoachState) -> dict:
    return {"result": {
        "ok": True,
        "answer": state.get("answer", ""),
        "citations": state.get("citations", []),
        "grounded": True, "abstained": False,
        "sources_used": [s["key"] for s in state.get("sources", [])],
        "grounding": "coursework+corpus" if state.get("student_context") else "corpus-only",
        "faithfulness": {"verdict": state["verdict"]["verdict"],
                         "unsupported": state["verdict"].get("unsupported", [])},
    }}


def downgrade(state: CoachState) -> dict:
    """Downgrade-never-commit: hand back the sources honestly, not unsupported prose."""
    return {"result": {
        "ok": True,
        "answer": ("I couldn't ground a full answer to that without overstating what "
                   "your enabled sources actually say. See the cited passages below — "
                   "tell me which part to dig into and I'll stay closer to the text."),
        "citations": state.get("citations", []),
        "grounded": True, "abstained": False,
        "sources_used": [s["key"] for s in state.get("sources", [])],
        "grounding": "downgraded",
        "faithfulness": {"verdict": state.get("verdict", {}).get("verdict", "unverified"),
                         "unsupported": state.get("verdict", {}).get("unsupported", [])},
    }}


# ── graph ─────────────────────────────────────────────────────────────────────

_APP = None


def build_graph():
    g = StateGraph(CoachState)
    g.add_node("resolve_sources", resolve_sources)
    g.add_node("retrieve", retrieve)
    g.add_node("assemble", assemble)
    g.add_node("abstain", abstain)
    g.add_node("generate", generate)
    g.add_node("judge", judge)
    g.add_node("prep_retry", prep_retry)
    g.add_node("finalize", finalize)
    g.add_node("downgrade", downgrade)

    g.set_entry_point("resolve_sources")
    g.add_edge("resolve_sources", "retrieve")
    g.add_edge("retrieve", "assemble")
    g.add_conditional_edges("assemble", route_after_assemble,
                            {"generate": "generate", "abstain": "abstain"})
    g.add_edge("abstain", END)
    g.add_edge("generate", "judge")
    g.add_conditional_edges("judge", route_after_judge,
                            {"finalize": "finalize", "prep_retry": "prep_retry",
                             "downgrade": "downgrade"})
    g.add_edge("prep_retry", "generate")
    g.add_edge("finalize", END)
    g.add_edge("downgrade", END)
    return g.compile()


def _graph():
    global _APP
    if _APP is None:
        _APP = build_graph()
    return _APP


async def run_coach(email: str, question: str,
                    history: list[dict] | None = None, top_k: int = 8) -> dict:
    """Entry point for the /coach/chat endpoint. Returns the response dict."""
    state = await _graph().ainvoke({
        "email": email, "question": question,
        "history": history or [], "top_k": top_k,
        "retried": False, "retry_extra": "",
    })
    return state.get("result") or {
        "ok": True, "answer": "", "citations": [], "grounded": False,
        "abstained": True, "faithfulness": {"verdict": "unverified", "unsupported": []},
    }
