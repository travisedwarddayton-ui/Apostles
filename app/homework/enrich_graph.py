"""The enrichment graph: turn a student's RAW answer into contextualised,
course-vocabulary-matched, FAITHFUL prose — via RAG over our datasets.

A generate→evaluate(gate)→refine→commit kernel built on the grounding contract,
so "enriching" can never fabricate. RAG sources (D: datasets + web fallback):
  · LMSChunk      — the course material (context), via gather_grounding
  · LMSConcept    — the course's domain TERMS (the target vocabulary), via COVERS
  · the paper     — the student's existing text (internal-consistency vocabulary)

Two gates keep it honest:
  · FAITHFUL — the enriched text asserts nothing not in the student's words or the
    retrieved sources (the faithfulness invariant);
  · FIDELITY — it is still the STUDENT'S point (elevated vocabulary, same claim),
    not enriched into something they didn't say.
On a persistent failure (D4) the student's RAW answer is kept — never a fabricated
"enrichment". Enriched replaces raw in the document; raw is preserved upstream.
"""

from __future__ import annotations

import logging
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.blocks import _normalise_blocks
from app.homework.grounding import gather_grounding, grounded_generate
from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_MAX_ROUNDS = 1


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def _course_concepts(email: str, course_lms_id: str | None, like: str, k: int = 15) -> list[str]:
    """The course's domain vocabulary (LMSConcept via COVERS), ranked by overlap
    with the student's answer so the enrichment prefers RELEVANT terms."""
    if not course_lms_id:
        return []
    try:
        rows = get_student_graph(email).query(
            "MATCH (c:LMSCourse {lms_id:$c})-[:COVERS]->(k:LMSConcept) RETURN k.name",
            {"c": course_lms_id}).result_set or []
    except Exception as e:
        logger.debug("concept fetch failed: %s", e)
        return []
    names = [r[0] for r in rows if r and r[0]]
    toks = {w for w in _norm(like).split() if len(w) > 3}
    ranked = sorted(names, key=lambda n: (-len(toks & set(_norm(n).split())), len(n)))
    return ranked[:k]


class EnrichState(TypedDict, total=False):
    email: str
    course_lms_id: Optional[str]
    assignment_lms_id: Optional[str]
    section: str
    answer: str            # the student's raw words (preserved)
    paper_text: str        # the paper so far (consistency)
    # working
    grounding: object      # Grounding
    vocab: list
    enriched: str
    faithful: bool
    unsupported: list
    fidelity_ok: bool
    vocab_ok: bool
    round: int
    # output
    blocks: list
    sources: list
    trace: list


_ENRICH_SYS = (
    "/no_think\n"
    "You ELEVATE a student's point into the course's scholarly vocabulary, grounded "
    "in the course material and consistent with their paper. PRESERVE their meaning "
    "and voice — it must stay recognisably THEIR point, just better expressed. Do "
    "NOT add any claim, fact, name, or example not in their words or the SOURCES. "
    "Prefer the course TERMS listed where they genuinely fit; don't force them. Cite "
    "material you draw on with [[s:ID]]. 1–3 sentences."
)
_ENRICH_SCHEMA = 'Output ONLY JSON: {"enriched":"<the elevated 1-3 sentences>"}'


async def retrieve_node(state: EnrichState) -> dict:
    g = await gather_grounding(
        email=state["email"], query=f"{state.get('section', '')} {state['answer']}",
        course_lms_id=state.get("course_lms_id"),
        assignment_lms_id=state.get("assignment_lms_id"), want_web=True)
    vocab = _course_concepts(state["email"], state.get("course_lms_id"), state["answer"])
    return {"grounding": g, "vocab": vocab, "round": 0,
            "trace": [f"retrieve · {len(g.sources)} sources, {len(vocab)} terms"]}


def _enrich_user(state: EnrichState) -> str:
    return (f"Student's point: {state['answer']}\nSection: {state.get('section', '')}\n"
            f"Course terms to prefer where they fit: {', '.join(state.get('vocab', []))}\n"
            f"Their paper so far:\n{(state.get('paper_text') or '(empty)')[:1200]}")


async def enrich_node(state: EnrichState) -> dict:
    res = await grounded_generate(
        system=_ENRICH_SYS, user=_enrich_user(state), grounding=state["grounding"],
        factual_keys=["enriched"], judge=True, max_tokens=300, temperature=0.3,
        schema_hint=_ENRICH_SCHEMA)
    return {"enriched": res.clean("enriched"), "faithful": res.verdict.ok(),
            "unsupported": res.verdict.unsupported,
            "trace": [f"enrich · faithful={res.verdict.ok()}"]}


async def _fidelity(answer: str, enriched: str) -> bool:
    if not enriched:
        return False
    system = ("/no_think\nDoes the REVISED text preserve the student's ORIGINAL "
              "point — the same core claim/meaning — just in richer vocabulary? It "
              "must NOT introduce or change to a different claim. Output ONLY JSON: "
              "{\"preserved\":bool}.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content":
                              f"Original: {answer}\nRevised: {enriched}\n\nReturn ONLY the JSON."}],
                            max_tokens=40, temperature=0.0)
        return bool(b.get("preserved", True)) if isinstance(b, dict) else True
    except QwenError:
        return True


async def evaluate_node(state: EnrichState) -> dict:
    fid = await _fidelity(state["answer"], state.get("enriched", ""))
    vocab = state.get("vocab") or []
    enriched_norm = _norm(state.get("enriched", ""))
    vocab_ok = (not vocab) or any(_norm(t) in enriched_norm for t in vocab)
    return {"fidelity_ok": fid, "vocab_ok": vocab_ok,
            "trace": [f"evaluate · fidelity={fid} vocab={vocab_ok}"]}


def _gate(state: EnrichState) -> str:
    # Faithfulness + fidelity are hard gates; vocab-match is a soft preference.
    ok = state.get("faithful", True) and state.get("fidelity_ok", True)
    if ok or int(state.get("round", 0)) >= _MAX_ROUNDS:
        return "commit"
    return "refine"


async def refine_node(state: EnrichState) -> dict:
    fixes = []
    if not state.get("faithful"):
        fixes.append("remove anything not in the student's words or the sources: "
                     + "; ".join(state.get("unsupported", [])[:2]))
    if not state.get("fidelity_ok"):
        fixes.append("you drifted from the student's actual point — restate THEIR point, just elevated")
    user = _enrich_user(state) + f"\n\nYour draft: {state.get('enriched')}\nFix: {' ; '.join(fixes)}"
    res = await grounded_generate(
        system=_ENRICH_SYS + "\nThis is a REVISION — fix the issues, keep it their point.",
        user=user, grounding=state["grounding"], factual_keys=["enriched"], judge=True,
        max_tokens=300, temperature=0.35, schema_hint=_ENRICH_SCHEMA)
    enriched = res.clean("enriched") or state.get("enriched")
    fid = await _fidelity(state["answer"], enriched)
    return {"enriched": enriched, "faithful": res.verdict.ok(),
            "unsupported": res.verdict.unsupported, "fidelity_ok": fid,
            "round": int(state.get("round", 0)) + 1, "trace": ["refine"]}


async def commit_node(state: EnrichState) -> dict:
    # D4: only commit the enrichment if it stayed faithful AND kept the student's
    # point; otherwise keep their RAW words — never a fabricated "enrichment".
    use_enriched = state.get("faithful", False) and state.get("fidelity_ok", False) and state.get("enriched")
    text = state["enriched"] if use_enriched else state["answer"]
    g = state.get("grounding")
    sources = [s.as_dict() for s in (g.sources if g else []) if s.kind in ("coursework", "web")]
    return {"blocks": _normalise_blocks([{"type": "paragraph", "text": text}]),
            "enriched": text, "sources": sources,
            "trace": [f"commit · used={'enriched' if use_enriched else 'raw'}"]}


def _build():
    g: StateGraph = StateGraph(EnrichState)
    g.add_node("retrieve", retrieve_node)
    g.add_node("enrich", enrich_node)
    g.add_node("evaluate", evaluate_node)
    g.add_node("refine", refine_node)
    g.add_node("commit", commit_node)
    g.add_edge(START, "retrieve")
    g.add_edge("retrieve", "enrich")
    g.add_edge("enrich", "evaluate")
    g.add_conditional_edges("evaluate", _gate, {"refine": "refine", "commit": "commit"})
    g.add_edge("refine", "evaluate")
    g.add_edge("commit", END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def enrich_answer(*, email: str, section: str, answer: str, paper_text: str = "",
                        course_lms_id: str | None = None,
                        assignment_lms_id: str | None = None) -> dict:
    """Enrich one raw answer into course-vocabulary-matched, faithful prose.
    Returns {blocks, enriched, sources, faithful, trace}. On failure to enrich
    faithfully, `enriched` is the student's original answer (D4)."""
    if not (answer or "").strip():
        return {"blocks": [], "enriched": "", "sources": [], "faithful": True, "trace": []}
    out = await _graph().ainvoke({
        "email": email, "section": section, "answer": answer, "paper_text": paper_text,
        "course_lms_id": course_lms_id, "assignment_lms_id": assignment_lms_id, "trace": [],
    })
    return {"blocks": out.get("blocks") or [], "enriched": out.get("enriched") or answer,
            "sources": out.get("sources") or [],
            "faithful": bool(out.get("faithful")), "trace": out.get("trace") or []}
