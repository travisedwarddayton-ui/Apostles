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
from app.homework.style import get_style_profile, style_directive
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_MAX_ROUNDS = 1


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


class EnrichState(TypedDict, total=False):
    email: str
    course_lms_id: Optional[str]
    assignment_lms_id: Optional[str]
    section: str
    section_purpose: str   # what this section is for (the question's intent)
    answer: str            # the student's raw words (preserved)
    paper_text: str        # the paper so far (consistency)
    samples: list          # the student's writing samples (for the voice model)
    # working
    grounding: object      # Grounding
    vocab: list
    style_dir: str         # voice directive from the student's style profile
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
    "You CRAFT the NEXT paragraph of the student's paper from their point — you are "
    "constructing one coherent essay, using their answer as the seed of what to "
    "write. Take their point and DEVELOP it: state it, then deepen and support it "
    "with the course material (analysis, the relevant concept, an example the "
    "SOURCES give you). Write a full paragraph (about 4–7 sentences), not a one-"
    "line rephrase.\n"
    "COHERENCE (critical): this paragraph CONTINUES the paper. Open by CONNECTING "
    "to what is already written (a transition that builds on the previous "
    "paragraph) and advance ONE continuous line of thought — do not restart, "
    "repeat, or write a standalone blurb. It must read as the next paragraph of a "
    "single essay that flows from the one before it.\n"
    "DISCIPLINE: the student's point stays CENTRAL — develop it, never replace or "
    "contradict it. Assert ONLY facts the student's words or the SOURCES support; "
    "do NOT invent specifics, examples, names, or figures. Prefer the course TERMS "
    "where they fit. Cite material you draw on with [[s:ID]]."
)
_ENRICH_SCHEMA = 'Output ONLY JSON: {"enriched":"<a developed paragraph, ~4-7 sentences>"}'


async def retrieve_node(state: EnrichState) -> dict:
    g = await gather_grounding(
        email=state["email"], query=f"{state.get('section', '')} {state['answer']}",
        course_lms_id=state.get("course_lms_id"),
        assignment_lms_id=state.get("assignment_lms_id"), want_web=True)
    # Model the student's VOICE from their own writing (the answer + prior samples)
    # so the enrichment sounds like them, not generic.
    samples = list(state.get("samples") or [])
    if state.get("answer"):
        samples = samples + [state["answer"]]
    profile = await get_style_profile(state["email"], samples)
    return {"grounding": g, "vocab": g.vocab, "round": 0,
            "style_dir": style_directive(profile),
            "trace": [f"retrieve · {len(g.sources)} sources, {len(g.vocab)} terms, "
                      f"voice={'modelled' if not profile.get('thin') else 'thin'}"]}


def _enrich_user(state: EnrichState) -> str:
    return (f"Student's point (the seed to develop): {state['answer']}\n"
            f"Section: {state.get('section', '')}"
            + (f" — {state['section_purpose']}" if state.get("section_purpose") else "") + "\n"
            f"Course terms to prefer where they fit: {', '.join(state.get('vocab', []))}\n"
            f"The paper so far (build on it, keep one through-line):\n"
            f"{(state.get('paper_text') or '(empty)')[:1500]}")


async def enrich_node(state: EnrichState) -> dict:
    res = await grounded_generate(
        system=_ENRICH_SYS + (state.get("style_dir") or ""), user=_enrich_user(state),
        grounding=state["grounding"], factual_keys=["enriched"], judge=True,
        max_tokens=650, temperature=0.35, schema_hint=_ENRICH_SCHEMA)
    return {"enriched": res.clean("enriched"), "faithful": res.verdict.ok(),
            "unsupported": res.verdict.unsupported,
            "trace": [f"enrich · faithful={res.verdict.ok()}"]}


async def _fidelity(answer: str, enriched: str) -> bool:
    if not enriched:
        return False
    system = ("/no_think\nThe REVISED text DEVELOPS the student's point into paper "
              "prose. Is the student's original point still PRESENT and CENTRAL — "
              "developed and supported, NOT replaced, contradicted, or buried under "
              "a different claim? Added grounded development, analysis, or context "
              "is FINE; only a changed/lost point fails. Output ONLY JSON: "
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
        fixes.append("you drifted from the student's point — keep THEIR point central, developed")
    user = _enrich_user(state) + f"\n\nYour draft: {state.get('enriched')}\nFix: {' ; '.join(fixes)}"
    res = await grounded_generate(
        system=_ENRICH_SYS + "\nThis is a REVISION — fix the issues, keep their point central.",
        user=user, grounding=state["grounding"], factual_keys=["enriched"], judge=True,
        max_tokens=650, temperature=0.35, schema_hint=_ENRICH_SCHEMA)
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
                        assignment_lms_id: str | None = None,
                        samples: list[str] | None = None,
                        section_purpose: str = "") -> dict:
    """Enrich one raw answer into course-vocabulary-matched, faithful prose IN THE
    STUDENT'S VOICE (modelled from `samples` — their prior writing). Returns
    {blocks, enriched, sources, faithful, trace}. On a faithfulness/fidelity
    failure, `enriched` is the student's original answer (D4)."""
    if not (answer or "").strip():
        return {"blocks": [], "enriched": "", "sources": [], "faithful": True, "trace": []}
    out = await _graph().ainvoke({
        "email": email, "section": section, "section_purpose": section_purpose,
        "answer": answer, "paper_text": paper_text,
        "course_lms_id": course_lms_id, "assignment_lms_id": assignment_lms_id,
        "samples": samples or [], "trace": [],
    })
    return {"blocks": out.get("blocks") or [], "enriched": out.get("enriched") or answer,
            "sources": out.get("sources") or [],
            "faithful": bool(out.get("faithful")), "trace": out.get("trace") or []}
