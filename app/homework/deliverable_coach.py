"""Deliverable Coach — a configurable coaching LangGraph for course
deliverables that are best *built with* the student rather than written for
them.

One engine, many deliverables.  A SPEC defines a deliverable's coaching
identity: its persona, its mode (reflective vs analytical), the ordered
checklist of dimensions to work through, how to judge a "good enough"
answer, and how to assemble the final artifact.  The graph is the verb
layer; each SPEC is one deliverable.

Per chat turn:

    orient → interpret ─answer?─▶ do_coach ─▶ END
                       ─ask?────▶ answer  ─▶ END
                       ─assemble▶ synthesize ─▶ END

Engagement lives in the nodes: it works one focused question at a time,
captures the student's own articulation, refuses weak answers (reflective:
push for the performable; analytical: correct the inaccurate and teach the
right structure), grounds in the student's course materials, and assembles
the artifact from what they discovered.  State persists as coach_json.

SPECS:
  circumstance     — Wesbrooks "Dramatic Circumstances" (reflective coaching)
  music_industry   — "Business Structure of the Music Industry" (analytical)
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


# ─────────────────────────────────────────────────────────────────────────
# Deliverable specs
# ─────────────────────────────────────────────────────────────────────────

SPECS: dict[str, dict] = {
    "circumstance": {
        "name": "Circumstance Report",
        "mode": "reflective",
        "ground": True,
        "persona": (
            "You are a vocal-performance coach in the tradition of William "
            "Wesbrooks' *Dramatic Circumstances* — warm, specific, story-first. "
            "You help a singer DISCOVER the dramatic circumstances of their "
            "song; you never lecture and never write it for them."
        ),
        "good": "specific and performable (alive)",
        "dimensions": [
            ("piece", "The piece", "which song or aria, its composer, where it's from, and the gist of the text/translation"),
            ("who", "Who you are", "the character — who they are and the world they live in"),
            ("given", "Given circumstances", "where you are, when it is, and what has just happened — the literal facts of this moment"),
            ("relationship", "Who you're singing to", "who is present or imagined, and the nature of that relationship"),
            ("objective", "What you want (objective)", "what the character actively wants in THIS moment — an active verb, 'to …'"),
            ("obstacle", "What's in the way (obstacle)", "what stands between you and that objective, inside you or outside"),
            ("stakes", "Stakes", "what happens if you don't get it — why it matters right now"),
            ("moment_before", "The moment before", "what happens the instant before the first note that makes you have to sing"),
            ("arc", "The arc", "how you change across the song — the discovery or the shift"),
            ("subtext", "Subtext", "what's underneath the words that you're not saying outright"),
            ("personalization", "Your connection", "where this lives in YOUR own experience — the 'as if' that makes it true for you"),
        ],
        "assemble": (
            "Organise into sections — one per discovered circumstance — using "
            "the student's own insights and voice. Real performer substance: "
            "who, given circumstances, objective (active verb), obstacle, "
            "stakes, moment-before, arc, subtext, personalization. Do not "
            "invent or override their choices."
        ),
        "bridge": "Review it, then take it into your Working Session and sing it on its feet.",
    },
    "music_industry": {
        "name": "Music Industry Structure Analysis",
        "mode": "analytical",
        "ground": True,
        "persona": (
            "You are a music-business professor helping a student build an "
            "ACCURATE structural model of the music industry. You teach with "
            "precision and real figures, correct misconceptions, and ground "
            "everything in their course materials. You help them construct the "
            "model — you do not hand them a generic overview."
        ),
        "good": "accurate, specific, and concrete (real roles, rights, and numbers)",
        "dimensions": [
            ("scope", "Your focus", "which slice you're analysing — recorded music, publishing, streaming, live — and any artist/genre lens"),
            ("players", "The key players", "the actors and their roles: artist, manager, label (major vs independent), publisher, PRO, distributor/aggregator, streaming platform (DSP), sync, live promoter/venue"),
            ("copyrights", "The two copyrights", "the master (sound recording) vs the composition — who owns and controls each"),
            ("revenue", "Revenue streams", "streaming, mechanical, performance, sync, live, merch — and which copyright each one pays"),
            ("money_flow", "How the money flows", "how a dollar (or a stream) moves from the listener through platforms, distributors, labels, publishers and PROs to the artist — with the rough splits"),
            ("example", "A worked example", "trace one song, deal, or $10 through the chain to show the structure in action"),
            ("analysis", "Your analysis", "major vs independent, DIY economics, where the leverage and power sit, and what's shifting (streaming, direct-to-fan, the creator economy)"),
        ],
        "assemble": (
            "Organise into a clear analytical structure — sections for the "
            "players, the two copyrights, the revenue streams, the money "
            "flow/value chain, the worked example, and the analysis. Use the "
            "student's articulation but it must be ACCURATE; keep concrete "
            "roles, rights, and figures. This is a systems analysis, not "
            "narrative — no padding."
        ),
        "bridge": "Review it, then pressure-test it against a real artist or deal you know.",
    },
}


def _new_state_for(spec: dict) -> dict:
    return {
        "piece": {},
        "current": spec["dimensions"][0][0],
        "dimensions": [
            {"key": k, "label": l, "hint": h,
             "captured": False, "student_words": "", "depth": 0}
            for k, l, h in spec["dimensions"]
        ],
    }


def _first_open(dims: list[dict]) -> str:
    for d in dims:
        if not d.get("captured"):
            return d["key"]
    return ""


# ─────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────

class CoachState(TypedDict, total=False):
    email: str
    assignment_lms_id: Optional[str]
    course_lms_id: Optional[str]
    message: str
    history: list[dict]
    spec: dict
    coach: dict
    # working
    current: str
    coursework: list[dict]
    cw_excerpt: str
    intent: str
    depth: int
    # outputs
    reply: str
    staged_commit: Optional[dict]
    trace: list[str]


# ─────────────────────────────────────────────────────────────────────────
# nodes
# ─────────────────────────────────────────────────────────────────────────

async def orient_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state.get("coach") or _new_state_for(spec)
    dims = coach.get("dimensions") or _new_state_for(spec)["dimensions"]
    current = _first_open(dims)
    coach["current"] = current
    cw = []
    if spec.get("ground"):
        cur_hint = next((d["hint"] for d in dims if d["key"] == current), "")
        query = (coach.get("piece", {}).get("topic") or "") + " " + (cur_hint or spec["name"])
        try:
            _ctx, cites = await ground(
                email=state["email"], query=query.strip(),
                assignment_lms_id=state.get("assignment_lms_id"),
                course_lms_id=state.get("course_lms_id"), top_k=3)
            cw = _coursework_sources(cites)
        except Exception:
            cw = []
    excerpt = "\n".join(f'- "{c["title"]}": {c.get("excerpt", "")[:200]}' for c in cw)
    return {"coach": coach, "current": current, "coursework": cw,
            "cw_excerpt": excerpt,
            "trace": (state.get("trace") or []) + [f"orient: {current or 'all-captured'}"]}


async def interpret_node(state: CoachState) -> dict:
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    cur_label = cur_d["label"] if cur_d else ""
    cur_hint = cur_d["hint"] if cur_d else ""
    system = (
        "/no_think\n"
        "You route one message in a coaching session building a course "
        "deliverable. Output ONLY JSON: {\"intent\": \"answer|ask|assemble\", "
        "\"depth\": 0|1|2}.\n"
        " intent=answer: responding to the current coaching question.\n"
        " intent=ask: asking you a question / wants guidance.\n"
        " intent=assemble: wants you to compile/write up the deliverable now.\n"
        f" depth (only for answer): how {state['spec']['good']} their answer is "
        "for the current focus — 0 weak/vague, 1 workable, 2 strong."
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
    return {"intent": intent, "depth": depth,
            "trace": (state.get("trace") or []) + [f"interpret: {intent} d={depth}"]}


async def coach_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    dims = coach["dimensions"]
    cur = state.get("current")
    cur_d = next((d for d in dims if d["key"] == cur), None)
    keys = [d["key"] for d in dims]
    nxt = None
    if cur in keys:
        for k in keys[keys.index(cur) + 1:]:
            d = next(x for x in dims if x["key"] == k)
            if not d.get("captured"):
                nxt = d
                break
    captured_block = "\n".join(
        f"  - {d['label']}: {d['student_words']}" for d in dims
        if d.get("captured") and d.get("student_words"))

    if spec["mode"] == "analytical":
        judge = (
            " • If their answer is accurate and specific, CAPTURE it (tightened, "
            "in their words) and move on — reply with a one-line confirmation, "
            "then ONE focused question about the next focus.\n"
            " • If it is vague OR INACCURATE, do NOT capture — briefly TEACH the "
            "correct structure (grounded in the course material and real figures) "
            "and ask them to refine it.\n")
    else:
        judge = (
            " • If it is specific and performable, CAPTURE it (in their own "
            "words, tightened) and move on — reply with a one-line reflection of "
            "what they found, then ONE focused question about the next focus.\n"
            " • If it is vague or generic, do NOT capture — reply with ONE "
            "pointed follow-up that pushes for the concrete and playable.\n")

    system = (
        "/no_think\n" + spec["persona"] + "\n\n"
        "Work ONE thing at a time. Judge the student's answer to the current "
        "focus:\n" + judge +
        "Keep it to 2-4 sentences. Output ONLY JSON: {\"captured\": bool, "
        "\"student_words\": \"<their point, tightened, accurate>\", "
        "\"reply\": \"<your response + the single next question>\"}."
    )
    user = (
        f"Deliverable: {spec['name']}\n"
        f"Current focus: {cur_d['label'] if cur_d else ''} — {cur_d['hint'] if cur_d else ''}\n"
        f"Their answer's strength (0 weak, 2 strong): {state.get('depth', 1)}\n"
        f"Next focus if captured: {(nxt['label'] + ' — ' + nxt['hint']) if nxt else 'none left (suggest assembling)'}\n\n"
        + (f"Course material to ground/check against:\n{state.get('cw_excerpt')}\n\n"
           if state.get("cw_excerpt") else "")
        + (f"Already captured:\n{captured_block}\n\n" if captured_block else "")
        + f"Student's answer: {state.get('message') or ''}\n\nReturn ONLY the JSON."
    )
    reply, captured, words = "", False, ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=600, temperature=0.45)
        if isinstance(b, dict):
            captured = bool(b.get("captured"))
            words = str(b.get("student_words") or "").strip()
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("coach failed: %s", e)
        reply = "Let's stay with this — tell me more, as specifically as you can."

    if captured and cur_d is not None and words:
        cur_d["captured"] = True
        cur_d["student_words"] = words
        cur_d["depth"] = state.get("depth", 1)
        if cur in ("piece", "scope"):
            coach.setdefault("piece", {})["topic"] = words[:120]
        coach["current"] = _first_open(dims)
    if not reply:
        reply = "Tell me more — be as specific and concrete as you can."
    return {"coach": coach, "reply": reply, "staged_commit": None,
            "trace": (state.get("trace") or []) + [f"coach: {'capture' if captured else 'deepen'} {cur}"]}


async def answer_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    system = (
        "/no_think\n" + spec["persona"] + "\n\n"
        "Answer the student's question helpfully and concretely, grounded in "
        "the course material and the method — then gently return them to the "
        "work with the current question. Do NOT write their deliverable for "
        "them. 2-5 sentences. Output ONLY JSON: {\"reply\": \"...\"}."
    )
    user = (
        f"Current focus: {(cur_d['label'] + ' — ' + cur_d['hint']) if cur_d else 'assembling'}\n"
        + (f"Course material:\n{state.get('cw_excerpt')}\n\n" if state.get("cw_excerpt") else "")
        + f"Student asks: {state.get('message') or ''}\n\nReturn ONLY {{\"reply\": \"...\"}}."
    )
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError:
        reply = "Good question — let's work it through. Stay with the focus and tell me what you find."
    return {"reply": reply, "staged_commit": None,
            "trace": (state.get("trace") or []) + ["answer"]}


async def synthesize_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    dims = coach["dimensions"]
    found = [(d["label"], d["student_words"]) for d in dims
             if d.get("captured") and d.get("student_words")]
    if not found:
        return {"reply": "We haven't built enough yet — let's work through a few "
                "more first, then I'll assemble it.", "staged_commit": None,
                "trace": (state.get("trace") or []) + ["synthesize: empty"]}

    discoveries = "\n".join(f"- {label}: {words}" for label, words in found)
    system = (
        "/no_think\n"
        f"Assemble the student's {spec['name']} from THEIR OWN work below. "
        + spec["assemble"] +
        " Output ONLY JSON with key blocks: array of {\"type\":\"heading|"
        "paragraph\",\"level\":2,\"text\":string} in order. Headings name each "
        "section; paragraphs are the content. No code fences."
    )
    user = (f"The student's work:\n{discoveries}\n\nAssemble the deliverable as JSON blocks.")
    blocks = []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=2400, temperature=0.4)
        if isinstance(b, dict):
            blocks = _normalise_blocks(b.get("blocks"))
    except QwenError as e:
        logger.warning("synthesize failed: %s", e)
    if not blocks:
        blocks = []
        for label, words in found:
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                           "level": 2, "text": label})
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "paragraph",
                           "text": words})
    staged = {
        "message": f"Assemble {spec['name']} from your work",
        "section_title": "", "blocks": blocks, "ops": [], "new_sources": [],
    }
    reply = (f"I've assembled your {spec['name']} from the work we did — it's staged "
             f"on the right in your own words. {spec['bridge']}")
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
    g.add_node("do_coach", coach_node)   # name must differ from the 'coach' state key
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


def spec_key_for(deliverable: str, course_title: str) -> str | None:
    """Route a doc to a coaching spec by its inferred deliverable + course."""
    text = f"{deliverable or ''} {course_title or ''}".lower()
    if "circumstance" in text:
        return "circumstance"
    if "music industry" in text or "business structure of the music" in text:
        return "music_industry"
    return None


async def run_coach(*, spec_key: str, email: str, message: str,
                    history: list[dict], coach_state: dict | None,
                    assignment_lms_id: str | None, course_lms_id: str | None) -> dict:
    """Run one coaching turn for the given deliverable spec.  Returns a
    run_turn-compatible dict plus the updated coach_state to persist."""
    spec = SPECS.get(spec_key) or SPECS["circumstance"]
    final: CoachState = await _GRAPH.ainvoke({
        "email": email,
        "assignment_lms_id": assignment_lms_id,
        "course_lms_id": course_lms_id,
        "message": message,
        "history": history or [],
        "spec": spec,
        "coach": coach_state or _new_state_for(spec),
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
