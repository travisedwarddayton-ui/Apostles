"""The creative-writing process, as a LangGraph.

Replaces the old monolithic converse prompt (which tried to detect ops, draft
content, lead, and cite in one call — and kept regurgitating its own examples)
and the regex/LLM routing glue that lived in the API layer. Now a single
graph classifies the student's intent and routes to ONE focused node:

    classify ──route──┬─ operation ─▶ apply_operation ─────────────▶ END
                      ├─ write     ─▶ retrieve ─▶ draft_content ───▶ END
                      ├─ coach     ─▶ coach_turn ───────────────────▶ END
                      ├─ draft_all ─▶ offer_full_draft ─────────────▶ END
                      └─ discuss   ─▶ discuss ──────────────────────▶ END

Why this shape:
  · one classifier (one Qwen call), explicit intents — no whack-a-mole regex,
    no "command swallowed by the coach";
  · each handler has a SMALL, single-purpose prompt, so it can't be confused
    into setting the title when asked to write a paragraph;
  · the deliverable coach is reused as a sub-graph for discovery deliverables.

Returns the same dict shape the API already consumes:
  {reply, staged_commit, coursework_sources, coach_state, trace}
"""

from __future__ import annotations

import logging
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.doc_graph import (_coursework_sources, _doc_to_text,
                                     _normalise_blocks, _normalise_ops)
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────
class ComposeState(TypedDict, total=False):
    # inputs
    email: str
    doc_id: str
    message: str
    title: str
    blocks: list[dict]
    history: list[dict]
    assignment_lms_id: Optional[str]
    assignment_title: Optional[str]
    course_lms_id: Optional[str]
    framework: Optional[dict]
    sources: list[dict]
    citation_style: str
    coach_spec: Optional[dict]      # set => this is a coached discovery deliverable
    coach_state: Optional[dict]
    suppress_commit: bool

    # working
    intent: str
    context_block: str
    coursework: list[dict]

    # outputs
    reply: str
    staged_commit: Optional[dict]
    coursework_sources: list[dict]
    coach_state_out: Optional[dict]
    trace: list[str]


def _sections(state: ComposeState) -> list[str]:
    fw = state.get("framework") or {}
    return [s.get("title") for s in (fw.get("sections") or []) if isinstance(s, dict) and s.get("title")]


# ─────────────────────────────────────────────────────────────────────────
# classify — the one place intent is decided
# ─────────────────────────────────────────────────────────────────────────
_VALID = ("operation", "write", "coach", "discuss", "draft_all")


async def classify_node(state: ComposeState) -> dict:
    # Explain/elaborate actions are pure Q&A — never touch the document.
    if state.get("suppress_commit"):
        return {"intent": "discuss", "trace": ["classify · discuss (suppress_commit)"]}

    coached = bool(state.get("coach_spec"))
    system = (
        "/no_think\n"
        "Route ONE message a student sent while writing a homework document. "
        'Output ONLY JSON: {"intent": "<one of '
        'operation|write|coach|discuss|draft_all>"}.\n'
        " • operation = an EXPLICIT IMPERATIVE to change the document's "
        "structure or metadata: 'set/create/build/rename the title', "
        "'switch citation style', 'add/rename/remove/reorder a section'. A "
        "description, statement, or reflection is NOT an operation even if it "
        "mentions the title — only an actual command is.\n"
        " • write = an explicit request to produce specific document CONTENT "
        "now — 'write the intro', 'draft a thesis', 'add a paragraph about X', "
        "'fill the conclusion'.\n"
        + ("  • coach = the student is giving their OWN content: a reflection, "
           "an experience, a choice, an analysis of their character or work, or "
           "an answer to the coaching question. For THIS coached deliverable, "
           "ANY substantive message that is not an explicit command or a "
           "question is coach.\n" if coached else "")
        + " • draft_all = an explicit request to write the ENTIRE paper / all "
        "sections at once.\n"
        " • discuss = a QUESTION, a request to explain, or chat with no "
        "document change (e.g. 'what should my thesis be?', 'explain X').\n"
        "Default: if it is not an explicit command or question"
        + (", it is coach.\n" if coached else ", it is discuss.\n")
        + "Pick the single best intent."
    )
    user = (
        f"Deliverable: {'coached discovery deliverable' if coached else 'standard paper'}\n"
        f"Section titles: {_sections(state) or '(none yet)'}\n"
        f"Current title: {state.get('title') or '(untitled)'}\n\n"
        f"Student message: {state.get('message') or ''}\n\nReturn ONLY the JSON."
    )
    intent = "coach" if coached else "discuss"   # safe default on failure
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=30, temperature=0)
        if isinstance(b, dict) and b.get("intent") in _VALID:
            intent = b["intent"]
    except QwenError as e:
        logger.debug("classify failed: %s", e)
    # A coach spec is required to actually coach; otherwise treat as write.
    if intent == "coach" and not coached:
        intent = "write"
    return {"intent": intent, "trace": [f"classify · {intent}"]}


def _route(state: ComposeState) -> str:
    return state.get("intent") or "discuss"


# ─────────────────────────────────────────────────────────────────────────
# operation — title / style / sections only
# ─────────────────────────────────────────────────────────────────────────
_OP_SCHEMA = (
    '{"reply": "<one short sentence: what you changed>", "ops": [ '
    '{"type":"set_title","title":str} | {"type":"set_style","style":"mla|apa|chicago|harvard"} '
    '| {"type":"rename_section","from":str,"to":str} | {"type":"add_section","title":str,"after":str} '
    '| {"type":"remove_section","title":str} | {"type":"reorder","order":[str,...]} ] }'
)


async def apply_operation_node(state: ComposeState) -> dict:
    system = (
        "/no_think\n"
        "The student dictated a STRUCTURAL or METADATA change to their document. "
        "Produce ONLY the matching operation(s). Use their literal value verbatim "
        "(if they say set the title to \"test\", the title is \"test\"). If they "
        "ask you to CREATE / BUILD / SUGGEST a value (e.g. 'create the title') "
        "and gave none, choose a strong, specific one yourself, grounded in the "
        "document's topic — not a placeholder. Use the EXACT current section "
        "titles for section ops.\n"
        "Do NOT write document prose here. Output ONLY JSON: " + _OP_SCHEMA
    )
    user = (
        f"Assignment: {state.get('assignment_title') or ''}\n"
        f"Current title: {state.get('title') or '(untitled)'}\n"
        f"Citation style: {state.get('citation_style') or 'mla'}\n"
        f"Current sections: {_sections(state)}\n"
        f"Document so far:\n{_doc_to_text(state.get('blocks') or [])[:1500]}\n\n"
        f"Student says: {state.get('message')}\n\nReturn ONLY the JSON."
    )
    reply, ops = "", []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=400, temperature=0.2)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            ops = _normalise_ops(b.get("ops"))
    except QwenError as e:
        logger.warning("operation node failed: %s", e)
    commit = {"message": reply or "Update the document", "section_title": "",
              "blocks": [], "ops": ops, "new_sources": []} if ops else None
    return {"reply": reply or "Done.", "staged_commit": commit,
            "coursework_sources": [], "trace": ["apply_operation"]}


# ─────────────────────────────────────────────────────────────────────────
# write — retrieve, then draft the requested CONTENT (only)
# ─────────────────────────────────────────────────────────────────────────
async def retrieve_node(state: ComposeState) -> dict:
    try:
        ctx, cites = await ground(
            email=state["email"], query=state.get("message") or "",
            assignment_lms_id=state.get("assignment_lms_id"),
            course_lms_id=state.get("course_lms_id"), top_k=6)
    except Exception as e:
        logger.debug("compose retrieve failed: %s", e)
        ctx, cites = "", []
    return {"context_block": ctx, "coursework": _coursework_sources(cites),
            "trace": [f"retrieve · {len(cites)} sources"]}


async def draft_content_node(state: ComposeState) -> dict:
    style = state.get("citation_style") or "mla"
    src_lines = "\n".join(
        f"  - id={s['id']} | \"{s.get('title','')}\"\n      {s.get('excerpt','')[:200]}"
        for s in (state.get("coursework") or [])) or "  (no course materials retrieved)"
    has_cw = bool(state.get("coursework"))
    system = (
        "/no_think\n"
        "Write ONLY the document CONTENT the student asked for (an intro, a "
        "thesis, a paragraph, a section) — as blocks. Do NOT set the title, do "
        "NOT change structure, do NOT paste prose into the reply.\n"
        "Block types: paragraph, bullet, number, quote. Inline: **bold**, "
        "*italic*, and citation tokens [[cite:ID|locator]].\n"
        + (" Ground the content in the course materials below and cite them by "
           "id; quote where it helps.\n" if has_cw else "")
        + "Output ONLY JSON: {\"reply\": \"<one short sentence: what you "
        "drafted>\", \"section_title\": \"<which section this fills, or ''>\", "
        "\"blocks\": [{\"type\":str,\"text\":str}], \"new_sources\": [ ... ] }."
    )
    user = (
        f"Document title: {state.get('title') or '(untitled)'}\n"
        f"Sections: {_sections(state)}\nCitation style: {style}\n"
        f"Course materials:\n{src_lines}\n\n"
        f"Student asks: {state.get('message')}\n\nReturn ONLY the JSON."
    )
    reply, blocks, section_title, new_sources = "", [], "", []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=1600, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            blocks = _normalise_blocks(b.get("blocks"))
            section_title = str(b.get("section_title") or "").strip()
            new_sources = [s for s in (b.get("new_sources") or [])
                           if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
    except QwenError as e:
        logger.warning("draft_content failed: %s", e)
    commit = {"message": reply or "Draft content", "section_title": section_title,
              "blocks": blocks, "ops": [], "new_sources": new_sources} if blocks else None
    return {"reply": reply or "Drafted it.", "staged_commit": commit,
            "coursework_sources": state.get("coursework") or [], "trace": ["draft_content"]}


# ─────────────────────────────────────────────────────────────────────────
# coach — reuse the deliverable coach for discovery deliverables
# ─────────────────────────────────────────────────────────────────────────
async def coach_turn_node(state: ComposeState) -> dict:
    from app.homework.deliverable_coach import run_coach
    res = await run_coach(
        spec=state["coach_spec"], email=state["email"], message=state["message"],
        history=state.get("history") or [], coach_state=state.get("coach_state"),
        assignment_lms_id=state.get("assignment_lms_id"),
        course_lms_id=state.get("course_lms_id"))
    return {"reply": res.get("reply") or "", "staged_commit": res.get("staged_commit"),
            "coursework_sources": res.get("coursework_sources") or [],
            "coach_state_out": res.get("coach_state"), "trace": ["coach_turn"]}


# ─────────────────────────────────────────────────────────────────────────
# discuss — grounded Q&A, no document change
# ─────────────────────────────────────────────────────────────────────────
async def discuss_node(state: ComposeState) -> dict:
    try:
        ctx, _cites = await ground(
            email=state["email"], query=state.get("message") or "",
            assignment_lms_id=state.get("assignment_lms_id"),
            course_lms_id=state.get("course_lms_id"), top_k=4)
    except Exception:
        ctx = ""
    system = (
        "/no_think\n"
        "You are the student's writing partner. Answer their question directly "
        "and concretely, grounded in the course material below where relevant. "
        "If they ask whether an idea is good or for a better one, GIVE a "
        "specific better idea — never just say 'be more specific'. Speak to "
        "them as 'you'. Do NOT change the document. 2-4 sentences. Output ONLY "
        'JSON: {"reply": "..."}.'
    )
    user = (f"Course material:\n{ctx[:2000] or '(none)'}\n\n"
            f"Document title: {state.get('title') or '(untitled)'}\n"
            f"Student asks: {state.get('message')}\n\nReturn ONLY {{\"reply\": \"...\"}}.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("discuss failed: %s", e)
    return {"reply": reply or "Let's keep going — what would you like to work on?",
            "staged_commit": None, "coursework_sources": [], "trace": ["discuss"]}


# ─────────────────────────────────────────────────────────────────────────
# draft_all — hand off to the autonomous writing graph (via the UI button)
# ─────────────────────────────────────────────────────────────────────────
async def offer_full_draft_node(state: ComposeState) -> dict:
    return {
        "reply": "I can draft the whole paper for you, grounded in your "
                 "course readings with citations — tap **⚡ draft** to start, "
                 "and I'll write every section.",
        "staged_commit": None, "coursework_sources": [], "trace": ["offer_full_draft"]}


# ─────────────────────────────────────────────────────────────────────────
# build + entry
# ─────────────────────────────────────────────────────────────────────────
def _build():
    g: StateGraph = StateGraph(ComposeState)
    g.add_node("classify", classify_node)
    g.add_node("apply_operation", apply_operation_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("draft_content", draft_content_node)
    g.add_node("coach_turn", coach_turn_node)
    g.add_node("discuss", discuss_node)
    g.add_node("offer_full_draft", offer_full_draft_node)

    g.add_edge(START, "classify")
    g.add_conditional_edges("classify", _route, {
        "operation": "apply_operation",
        "write": "retrieve",
        "coach": "coach_turn",
        "discuss": "discuss",
        "draft_all": "offer_full_draft",
    })
    g.add_edge("retrieve", "draft_content")
    for n in ("apply_operation", "draft_content", "coach_turn", "discuss", "offer_full_draft"):
        g.add_edge(n, END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def run_compose_turn(*, email: str, doc_id: str, title: str, message: str,
                           blocks: list[dict], history: list[dict],
                           assignment_lms_id: str | None, assignment_title: str | None,
                           course_lms_id: str | None, framework: dict | None,
                           sources: list[dict], citation_style: str,
                           coach_spec: dict | None = None,
                           coach_state: dict | None = None,
                           suppress_commit: bool = False) -> dict:
    """One turn of the interactive writing process. Returns a dict the API
    consumes unchanged: {reply, staged_commit, coursework_sources, coach_state,
    trace}."""
    out = await _graph().ainvoke({
        "email": email, "doc_id": doc_id, "title": title, "message": message,
        "blocks": blocks or [], "history": history or [],
        "assignment_lms_id": assignment_lms_id, "assignment_title": assignment_title,
        "course_lms_id": course_lms_id, "framework": framework,
        "sources": sources or [], "citation_style": citation_style or "mla",
        "coach_spec": coach_spec, "coach_state": coach_state,
        "suppress_commit": bool(suppress_commit), "trace": [],
    })
    return {
        "reply": out.get("reply") or "",
        "staged_commit": out.get("staged_commit"),
        "coursework_sources": out.get("coursework_sources") or [],
        "coach_state": out.get("coach_state_out"),
        "intent": out.get("intent"),
        "trace": out.get("trace") or [],
    }
