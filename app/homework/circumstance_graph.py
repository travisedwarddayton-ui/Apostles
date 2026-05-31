"""Circumstance Report Coach — a specialised LangGraph for NYU Vocal
Performance's signature deliverable (Wesbrooks, *Dramatic Circumstances*).

A Circumstance Report is a singer's preparation document: a Stanislavski-
influenced analysis of the *dramatic circumstances* of a specific song/aria
so the performer can live inside the story.  Wesbrooks' method is a COACHING
DIALOGUE (his book is coaching transcripts), so this graph coaches the
student to discover the circumstances of THEIR song and assembles the report
from THEIR own words — it never writes the report for them.

Per chat turn:

    orient → interpret ──answer?──▶ coach ──▶ END
                       ──ask?─────▶ answer ─▶ END
                       ──assemble?▶ synthesize ─▶ END

Engagement is in the nodes: it works one "alive" question at a time, refuses
shallow answers and pushes for performable specificity, captures the
student's words, and bridges to the Working Session at the end.

State lives on the :HomeworkDoc as coach_json and is threaded back each turn.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.doc_graph import _coursework_sources, _normalise_blocks
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


# The dramatic-circumstance dimensions, in coaching order. Each is one focused
# discovery; the report is built from the student's answers to these.
DIMENSIONS: list[tuple[str, str, str]] = [
    ("piece", "The piece",
     "which song or aria, its composer, where it's from, and the gist of the text/translation"),
    ("who", "Who you are",
     "the character — who they are and the world they live in"),
    ("given", "Given circumstances",
     "where you are, when it is, and what has just happened — the literal facts of this moment"),
    ("relationship", "Who you're singing to",
     "who is present or imagined, and the nature of that relationship"),
    ("objective", "What you want (objective)",
     "what the character actively wants in THIS moment — an active verb, 'to …'"),
    ("obstacle", "What's in the way (obstacle)",
     "what stands between you and that objective, inside you or outside"),
    ("stakes", "Stakes",
     "what happens if you don't get it — why it matters right now"),
    ("moment_before", "The moment before",
     "what happens the instant before the first note that makes you have to sing"),
    ("arc", "The arc",
     "how you change across the song — the discovery or the shift"),
    ("subtext", "Subtext",
     "what's underneath the words that you're not saying outright"),
    ("personalization", "Your connection",
     "where this lives in YOUR own experience — the 'as if' that makes it true for you"),
]
_DIM_LABEL = {k: l for k, l, _ in DIMENSIONS}


class CoachState(TypedDict, total=False):
    email: str
    assignment_lms_id: Optional[str]
    course_lms_id: Optional[str]
    message: str
    history: list[dict]
    coach: dict                 # {piece, current, dimensions:[{key,label,hint,captured,student_words,depth}]}
    # working
    current: str
    coursework: list[dict]
    cw_excerpt: str
    intent: str                 # answer | ask | assemble
    depth: int                  # 0-2 for the current dimension's answer
    # outputs
    reply: str
    staged_commit: Optional[dict]
    trace: list[str]


def new_coach_state() -> dict:
    return {
        "piece": {},
        "current": DIMENSIONS[0][0],
        "dimensions": [
            {"key": k, "label": l, "hint": h,
             "captured": False, "student_words": "", "depth": 0}
            for k, l, h in DIMENSIONS
        ],
    }


def _first_open(dims: list[dict]) -> str:
    for d in dims:
        if not d.get("captured"):
            return d["key"]
    return ""  # all captured


def _progress_line(dims: list[dict]) -> str:
    done = [d["label"] for d in dims if d.get("captured")]
    open_ = [d["label"] for d in dims if not d.get("captured")]
    return (f"Captured: {', '.join(done) or '(none yet)'}\n"
            f"Still open: {', '.join(open_) or '(all done)'}")


# ─────────────────────────────────────────────────────────────────────────
# nodes
# ─────────────────────────────────────────────────────────────────────────

async def orient_node(state: CoachState) -> dict:
    coach = state.get("coach") or new_coach_state()
    dims = coach.get("dimensions") or new_coach_state()["dimensions"]
    current = _first_open(dims)
    coach["current"] = current
    # Ground in the course book + the student's song, if retrievable.
    query = (coach.get("piece", {}).get("song") or "") + \
        " dramatic circumstances given circumstances objective obstacle"
    try:
        _ctx, cites = await ground(
            email=state["email"], query=query.strip(),
            assignment_lms_id=state.get("assignment_lms_id"),
            course_lms_id=state.get("course_lms_id"), top_k=3)
        cw = _coursework_sources(cites)
    except Exception:
        cw = []
    excerpt = "\n".join(f'- "{c["title"]}": {c.get("excerpt", "")[:200]}' for c in cw)
    trace = list(state.get("trace") or [])
    trace.append(f"orient: current={current or 'all-captured'}")
    return {"coach": coach, "current": current, "coursework": cw,
            "cw_excerpt": excerpt, "trace": trace}


async def interpret_node(state: CoachState) -> dict:
    coach = state["coach"]
    cur = state.get("current")
    cur_label = _DIM_LABEL.get(cur, "")
    cur_hint = next((d["hint"] for d in coach["dimensions"] if d["key"] == cur), "")
    system = (
        "/no_think\n"
        "You route one message in a singer's coaching session on the dramatic "
        "circumstances of their song. Output ONLY JSON: {\"intent\": "
        "\"answer|ask|assemble\", \"depth\": 0|1|2}.\n"
        " intent=answer: they're responding to the current coaching question.\n"
        " intent=ask: they're asking you a question / want guidance.\n"
        " intent=assemble: they want you to compile/write up the report now.\n"
        " depth (only meaningful for answer): how specific and ALIVE their "
        "answer is for the current focus — 0 generic/vague, 1 workable, 2 vivid "
        "and performable."
    )
    user = (f"Current focus: {cur_label} — {cur_hint}\n\n"
            f"Student says: {state.get('message') or ''}\n\nReturn ONLY the JSON.")
    intent, depth = "answer", 1
    if not cur:
        intent = "assemble"
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=120, temperature=0.1)
        if isinstance(b, dict):
            iv = str(b.get("intent") or "").lower()
            if iv in ("answer", "ask", "assemble"):
                intent = iv
            try:
                depth = max(0, min(2, int(b.get("depth", 1))))
            except (TypeError, ValueError):
                depth = 1
    except QwenError:
        pass
    trace = list(state.get("trace") or [])
    trace.append(f"interpret: {intent} depth={depth}")
    return {"intent": intent, "depth": depth, "trace": trace}


async def coach_node(state: CoachState) -> dict:
    """Capture an alive answer (in the student's words) and pose the next
    question; or push for specificity on a shallow one — never accept generic."""
    coach = state["coach"]
    dims = coach["dimensions"]
    cur = state.get("current")
    cur_d = next((d for d in dims if d["key"] == cur), None)
    cur_label = _DIM_LABEL.get(cur, "")
    nxt = None
    # the dimension AFTER the current open one (for forward momentum)
    keys = [d["key"] for d in dims]
    if cur in keys:
        for k in keys[keys.index(cur) + 1:]:
            d = next(x for x in dims if x["key"] == k)
            if not d.get("captured"):
                nxt = d
                break

    captured_block = "\n".join(
        f"  - {d['label']}: {d['student_words']}" for d in dims
        if d.get("captured") and d.get("student_words"))
    system = (
        "/no_think\n"
        "You are a vocal-performance coach in the tradition of William "
        "Wesbrooks' *Dramatic Circumstances* — warm, specific, story-first. "
        "You help a singer DISCOVER the dramatic circumstances of their song; "
        "you never lecture and never write it for them.\n\n"
        "Work ONE thing at a time. Judge the student's answer to the current "
        "focus:\n"
        " • If it is specific and performable, CAPTURE it (in their own words, "
        "tightened) and move on — reply with a one-line reflection of what they "
        "found, then ONE focused question about the next focus.\n"
        " • If it is vague or generic, do NOT capture — reply with ONE pointed "
        "follow-up that pushes for the concrete and playable (tie it to the "
        "actual lyric/situation, e.g. 'leaving him — what do you need him to "
        "understand before you walk out?').\n"
        "Keep it to 2-4 sentences. Output ONLY JSON: "
        "{\"captured\": bool, \"student_words\": \"<their discovery, tightened, "
        "in their voice>\", \"reply\": \"<reflection + the single next question>\"}."
    )
    user = (
        f"Current focus: {cur_label} — {cur_d['hint'] if cur_d else ''}\n"
        f"Depth of their answer (0 vague, 2 vivid): {state.get('depth', 1)}\n"
        f"Next focus if you capture this one: "
        f"{(nxt['label'] + ' — ' + nxt['hint']) if nxt else 'none left (suggest assembling the report)'}\n\n"
        + (f"Course material to ground your questions:\n{state.get('cw_excerpt')}\n\n"
           if state.get("cw_excerpt") else "")
        + (f"Already discovered:\n{captured_block}\n\n" if captured_block else "")
        + f"Student's answer: {state.get('message') or ''}\n\nReturn ONLY the JSON."
    )
    reply, captured, words = "", False, ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=500, temperature=0.5)
        if isinstance(b, dict):
            captured = bool(b.get("captured"))
            words = str(b.get("student_words") or "").strip()
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("coach failed: %s", e)
        reply = "Let's stay with this a moment — tell me more, as specifically as you can."

    if captured and cur_d is not None and words:
        cur_d["captured"] = True
        cur_d["student_words"] = words
        cur_d["depth"] = state.get("depth", 1)
        if cur == "piece":
            coach.setdefault("piece", {})["song"] = words[:120]
        coach["current"] = _first_open(dims)
    if not reply:
        reply = "Tell me more — what exactly is happening for you in this moment?"
    trace = list(state.get("trace") or [])
    trace.append(f"coach: {'captured ' + cur if captured else 'sharpen ' + str(cur)}")
    return {"coach": coach, "reply": reply, "staged_commit": None, "trace": trace}


async def answer_node(state: CoachState) -> dict:
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    system = (
        "/no_think\n"
        "You are a vocal-performance coach (Wesbrooks' *Dramatic Circumstances* "
        "method). Answer the singer's question helpfully and concretely, "
        "grounded in the song and the method — then gently return them to the "
        "work with the current question. Do NOT write their report for them. "
        "2-5 sentences. Output ONLY JSON: {\"reply\": \"...\"}."
    )
    user = (
        f"Current focus: {(cur_d['label'] + ' — ' + cur_d['hint']) if cur_d else 'assembling the report'}\n"
        + (f"Course material:\n{state.get('cw_excerpt')}\n\n" if state.get("cw_excerpt") else "")
        + f"Student asks: {state.get('message') or ''}\n\nReturn ONLY {{\"reply\": \"...\"}}."
    )
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=500, temperature=0.45)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError:
        reply = "Good question — let's work it through together. Stay with the moment and tell me what you find."
    return {"reply": reply, "staged_commit": None,
            "trace": (state.get("trace") or []) + ["answer"]}


async def synthesize_node(state: CoachState) -> dict:
    """Assemble the Circumstance Report from the student's captured discoveries
    — their words, organised — and stage it for review."""
    coach = state["coach"]
    dims = coach["dimensions"]
    found = [(d["label"], d["student_words"]) for d in dims
             if d.get("captured") and d.get("student_words")]
    if not found:
        return {"reply": "We haven't discovered enough yet — let's keep working a "
                "few of the circumstances first, then I'll assemble your report.",
                "staged_commit": None,
                "trace": (state.get("trace") or []) + ["synthesize: nothing captured"]}

    discoveries = "\n".join(f"- {label}: {words}" for label, words in found)
    system = (
        "/no_think\n"
        "Assemble a singer's Circumstance Report from THEIR OWN discoveries "
        "below (Wesbrooks' *Dramatic Circumstances*). Organise it into clear "
        "sections — one per discovered circumstance — using the student's own "
        "insights and voice. Do NOT invent new content, override their choices, "
        "or pad it. Real performer substance: who, given circumstances, "
        "objective (active verb), obstacle, stakes, moment-before, arc, "
        "subtext, personalization.\n"
        "Output ONLY JSON with key blocks: array of "
        "{\"type\":\"heading|paragraph\",\"level\":2,\"text\":string} in order. "
        "Headings name each section; paragraphs are the content. No code fences."
    )
    user = (f"The singer's discoveries:\n{discoveries}\n\n"
            "Assemble the Circumstance Report as the JSON blocks.")
    blocks = []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=2200, temperature=0.4)
        if isinstance(b, dict):
            blocks = _normalise_blocks(b.get("blocks"))
    except QwenError as e:
        logger.warning("synthesize failed: %s", e)

    if not blocks:
        # Fallback: deterministic assembly straight from captured words.
        blocks = []
        for label, words in found:
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                           "level": 2, "text": label})
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "paragraph",
                           "text": words})

    staged = {
        "message": "Assemble Circumstance Report from your discoveries",
        "section_title": "",
        "blocks": blocks,
        "ops": [],
        "new_sources": [],
    }
    reply = ("I've assembled your Circumstance Report from the work we did — it's "
             "staged on the right in your own words. Review it, then take it into "
             "your Working Session and sing it on its feet.")
    return {"reply": reply, "staged_commit": staged,
            "trace": (state.get("trace") or []) + [f"synthesize: {len(blocks)} blocks"]}


def _route(state: CoachState) -> str:
    intent = state.get("intent") or "answer"
    if intent == "assemble" or not state.get("current"):
        return "synthesize"
    if intent == "ask":
        return "answer"
    return "do_coach"


def _build():
    g = StateGraph(CoachState)
    g.add_node("orient", orient_node)
    g.add_node("interpret", interpret_node)
    g.add_node("do_coach", coach_node)   # node name must differ from the 'coach' state key
    g.add_node("answer", answer_node)
    g.add_node("synthesize", synthesize_node)
    g.add_edge(START, "orient")
    g.add_edge("orient", "interpret")
    g.add_conditional_edges("interpret", _route,
                            {"do_coach": "do_coach", "answer": "answer", "synthesize": "synthesize"})
    g.add_edge("do_coach", END)
    g.add_edge("answer", END)
    g.add_edge("synthesize", END)
    return g.compile()


_GRAPH = _build()


async def run_coach(*, email: str, message: str, history: list[dict],
                    coach_state: dict | None, assignment_lms_id: str | None,
                    course_lms_id: str | None) -> dict:
    """Run one coaching turn.  Returns a run_turn-compatible dict plus the
    updated coach_state to persist: {reply, staged_commit, coursework_sources,
    citations, coach_state, trace}."""
    final: CoachState = await _GRAPH.ainvoke({
        "email": email,
        "assignment_lms_id": assignment_lms_id,
        "course_lms_id": course_lms_id,
        "message": message,
        "history": history or [],
        "coach": coach_state or new_coach_state(),
        "trace": [],
    })
    return {
        "reply": final.get("reply") or "",
        "staged_commit": final.get("staged_commit"),
        "coursework_sources": final.get("coursework") or [],
        "citations": [],
        "coach_state": final.get("coach"),
        "trace": final.get("trace") or [],
    }
