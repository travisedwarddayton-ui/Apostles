"""Deliverable Coach — a configurable coaching LangGraph for course
deliverables that are best *built with* the student rather than written for
them.

One engine, ANY paper — and every paper is an ANALYSIS. A spec defines the
analysis's coaching identity: its persona, the ordered ANALYTICAL FACETS of the
subject to work through, what a strong point looks like, and how to assemble the
whole. Specs are NOT hardcoded and there is NO per-type / reflective-vs-analytical
branching — they are derived per (deliverable, course) from data by
app/homework/deliverable_spec.coaching_spec_for() and passed in. The graph is the
verb layer; the data-derived spec is the noun.

Per chat turn:

    orient → interpret ─answer?─▶ do_coach ─▶ END
                       ─ask?────▶ answer  ─▶ END
                       ─assemble▶ synthesize ─▶ END

CONTINUOUS ACCRETION: each answer EXTENDS the current facet's paragraph (it gets
richer) and re-enriches it grounded in the course material and connected to the
prior paragraphs; the live doc is rebuilt + auto-applied every turn, so the paper
grows on the page with every question. We advance to the next facet — a new
connected paragraph — only when the current one holds a clear analytical point.
State persists as coach_json.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.blocks import _coursework_sources, _normalise_blocks
from app.homework.enrich_graph import enrich_answer
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Appended after every spec persona so the coach always speaks AS the student's
# partner — never impersonates the instructor or talks about "students".
_TUTOR_GUARD = (
    "\n\nYou are THE STUDENT'S coach, working alongside them — speak TO them as "
    "'you'. You are NOT the professor and never impersonate the instructor; "
    "never refer to 'students' in the third person or give instructor / "
    "prompt-design advice. When the student asks whether an idea is good or for "
    "a better one, give a concrete, grounded better idea — never just tell them "
    "to 'refine it' or 'be more specific'.\n"
    "FAITHFULNESS (critical): use the student's EXACT words for any song, work, "
    "title, name, or specific term they give — quote it verbatim; never rename, "
    "'correct', translate, or substitute a different one. Expand an obvious "
    "abbreviation faithfully (e.g. 'hwy to hell' = 'Highway to Hell'), never into "
    "a different title. Never attribute to them a choice, work, or claim they did "
    "not actually make. If you're unsure what they meant, ask — do not guess a "
    "title.\n\n"
)


# ─────────────────────────────────────────────────────────────────────────
# Deliverable specs
# ─────────────────────────────────────────────────────────────────────────

# No hardcoded per-deliverable specs.  Specs are derived per (deliverable,
# course) by app/homework/deliverable_spec.coaching_spec_for().  This generic
# spec is only the absolute fallback if run_coach is ever called without one.
_GENERIC_SPEC: dict = {
    "name": "Analysis",
    "mode": "analytical",
    "ground": True,
    "persona": (
        "You are a coach helping you analyse your chosen subject, facet by facet, "
        "in your own voice and grounded in the course materials. You draw out a "
        "specific claim for each facet and never write the analysis for you."
    ),
    "good": "a specific, grounded analytical point in your own voice",
    "dimensions": [
        ("subject", "Subject & angle", "the subject you are analysing and the specific angle or question you are taking on it"),
        ("evidence", "What's there", "the concrete features, examples, or details of the subject that your analysis rests on"),
        ("analysis", "Your reading", "what you make of those features — your specific interpretive claim"),
        ("significance", "Why it matters", "the larger point the analysis lands — the takeaway and its stakes"),
    ],
    "assemble": "Organise the facet-paragraphs into one coherent analysis in your own words.",
    "bridge": "Review it and refine.",
}


def _new_state_for(spec: dict) -> dict:
    return {
        "piece": {},
        "current": spec["dimensions"][0][0],
        "dimensions": [
            {"key": k, "label": l, "hint": h,
             "done": False, "captured": False, "student_words": "",
             "enriched": "", "depth": 0}
            for k, l, h in spec["dimensions"]
        ],
    }


def _is_done(d: dict) -> bool:
    # 'done' = we've moved past this facet. Legacy docs only have 'captured';
    # treat a legacy captured facet as done so we don't re-coach it from scratch.
    return bool(d.get("done", d.get("captured", False)))


def _first_open(dims: list[dict]) -> str:
    """The current facet = the first one we haven't moved past yet. A facet stays
    'open' (the live focus) while the student keeps deepening it, so its paragraph
    can grow turn over turn before we advance."""
    for d in dims:
        if not _is_done(d):
            return d["key"]
    return ""


def _has_content(d: dict) -> bool:
    return bool((d.get("enriched") or d.get("student_words") or "").strip())


def _accumulate(old: str, new: str) -> str:
    """Grow a facet's articulation across turns: append the new point to what the
    student already said for this facet (so the paragraph gets richer), avoiding
    duplication. This is what makes paragraphs get BIGGER, not just appear once."""
    old = (old or "").strip()
    new = (new or "").strip()
    if not new:
        return old
    if not old or new.lower() in old.lower():
        return old or new
    if old.lower() in new.lower():       # the new phrasing subsumes the old
        return new[:1400]
    return (old + " " + new).strip()[:1400]


def _reconcile_dimensions(coach: dict, spec: dict) -> dict:
    """Keep the coach's dimensions in sync with the CURRENT spec. If the spec has
    changed (e.g. the derivation was fixed), migrate: rebuild the dimension list
    from the spec, carrying over any captured value whose key still exists — so a
    stale coach_json can't keep coaching dimensions the spec no longer has (the
    'why coaching?' leak survived on already-molded docs)."""
    spec_dims = spec.get("dimensions") or []
    cur = coach.get("dimensions") or []
    if [d[0] for d in spec_dims] == [d.get("key") for d in cur]:
        return coach
    by_key = {d.get("key"): d for d in cur}
    coach["dimensions"] = [
        {"key": k, "label": l, "hint": h,
         "done": _is_done(by_key.get(k, {})) if k in by_key else False,
         "captured": bool(by_key.get(k, {}).get("captured")),
         "student_words": by_key.get(k, {}).get("student_words", ""),
         "enriched": by_key.get(k, {}).get("enriched", ""),
         "depth": by_key.get(k, {}).get("depth", 0)}
        for k, l, h in spec_dims]
    coach["current"] = _first_open(coach["dimensions"])
    return coach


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
    coach = _reconcile_dimensions(coach, spec)   # migrate stale dimensions to the current spec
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
        "You route one message in a GUIDED coaching session that builds a course "
        "deliverable piece by piece. Output ONLY JSON: {\"intent\": "
        "\"answer|ask|assemble\", \"depth\": 0|1|2}.\n"
        " intent=answer: responding to the current question, OR starting/continuing "
        "the work — 'let's start', 'let's build the paper', 'begin', 'help me build', "
        "'keep going', 'next'. This is the DEFAULT; it CONTINUES the guided build.\n"
        " intent=ask: asking you a question / wants guidance.\n"
        " intent=assemble: ONLY an explicit request to COMPILE/FINALISE the finished "
        "deliverable from work ALREADY done — 'assemble it', 'write it up now', "
        "'put the report together', 'I'm done, compile it'. 'Start building' is NOT "
        "assemble.\n"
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


def _live_blocks(coach: dict) -> list[dict]:
    """The document as a live mirror that GROWS every turn: a section per facet
    that has any content yet (including the one being actively deepened), showing
    the ENRICHED paragraph where the enrichment graph produced a faithful one,
    else the student's own words. No separate 'Subject' block — the first facet
    IS the subject-and-angle, so the analysis reads as one continuous paper."""
    from app.homework.grounding import strip_stags
    raw: list[dict] = []
    for d in coach.get("dimensions", []):
        if _has_content(d):
            raw.append({"type": "heading", "level": 2, "text": d["label"]})
            # strip_stags defensively clears any internal grounding tag that leaked
            # into a stored 'enriched' value before the fix.
            raw.append({"type": "paragraph",
                        "text": strip_stags(d.get("enriched") or d["student_words"])})
    return _normalise_blocks(raw)


def _paper_so_far(coach: dict, *, exclude_key: str | None = None) -> str:
    """The analysis written so far — fed to enrichment so each new/continuing
    paragraph CONNECTS to the previous ones and keeps the vocabulary consistent.
    Excludes the facet currently being (re)written so it connects to PRIOR prose,
    not to itself."""
    parts = []
    for d in coach.get("dimensions", []):
        if d.get("key") == exclude_key:
            continue
        if _has_content(d):
            parts.append(f"{d['label']}: {d.get('enriched') or d['student_words']}")
    return "\n".join(parts)[:1500]


async def _coach_title(spec: dict, topic: str) -> str:
    """A concise title from the SUBJECT the student named. FAITHFUL: a generated
    title is accepted only if it reflects the student's subject; otherwise we fall
    back to a title built deterministically from their exact words (never invent a
    different subject — this is what caught a hallucinated 'Jingle Bells')."""
    fallback = f"{topic} — {spec['name']}"
    system = ("/no_think\nWrite a concise, specific title for this deliverable, "
              "based ONLY on the deliverable type and the student's chosen subject "
              "— do not invent any detail not given. 4–10 words, no quotes. Output "
              "ONLY JSON: {\"title\":str}.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content":
                              f"Deliverable: {spec['name']}\nSubject: {topic}\n\nReturn ONLY the JSON."}],
                            max_tokens=40, temperature=0.3)
        t = str((b or {}).get("title") or "").strip().strip('"') if isinstance(b, dict) else ""
    except QwenError:
        t = ""
    # Faithfulness gate: the title must carry a meaningful word from the subject.
    subj_words = {w for w in topic.lower().split() if len(w) > 2}
    if t and subj_words and any(w in t.lower() for w in subj_words):
        return t
    return fallback


async def coach_node(state: CoachState) -> dict:
    """One turn of CONTINUOUS ACCRETION. Every substantive answer extends the
    CURRENT facet's paragraph (it gets bigger/richer) and re-enriches it grounded
    in the course material + connected to the prior paragraphs. We advance to the
    next facet — a NEW connected paragraph — only when this one holds a clear
    analytical point (move_on). So every question visibly grows the paper, and the
    paper reads as one continuous analysis."""
    spec = state["spec"]
    coach = state["coach"]
    dims = coach["dimensions"]
    cur = state.get("current") or _first_open(dims)
    cur_d = next((d for d in dims if d["key"] == cur), None)
    keys = [d["key"] for d in dims]
    nxt = None
    if cur in keys:
        for k in keys[keys.index(cur) + 1:]:
            d = next(x for x in dims if x["key"] == k)
            if not _is_done(d):
                nxt = d
                break

    system = (
        "/no_think\n" + spec["persona"] + _TUTOR_GUARD +
        "You are building an ANALYSIS of the student's subject ONE facet at a time; "
        "the analysis grows on the page as you go. For the CURRENT facet:\n"
        " • Distil what the student just said into 1-2 tightened, accurate "
        "sentences in THEIR voice (student_words) — this becomes or EXTENDS this "
        "facet's paragraph. If their answer is vague or inaccurate, still distil "
        "the usable core, and in your reply TEACH the sharper analytical version "
        "(grounded in the course material) and ask them to make it specific.\n"
        " • move_on: true (DEFAULT) once this facet holds a specific analytical "
        "point worth its paragraph — open the NEXT facet. Set false ONLY when "
        "their answer is too vague to form even one real analytical sentence and "
        "one more nudge on THIS facet is needed.\n"
        " • reply (2-4 sentences, college-level register, never casual filler): "
        "reflect their point in analytical terms, then ask ONE focused question — "
        "deepening THIS facet (move_on=false) or opening the NEXT facet "
        "(move_on=true).\n"
        "ALSO: if the message names the SUBJECT being analysed, record it in 'topic' "
        "(faithfully; expand an obvious abbreviation to the SAME title; never "
        "substitute another work). Otherwise leave 'topic' empty.\n"
        "Output ONLY JSON: {\"move_on\": bool, \"student_words\": \"<their point, "
        "tightened, accurate>\", \"topic\": \"<subject named, faithfully, or "
        "empty>\", \"reply\": \"<your response + the single next question>\"}."
    )
    user = (
        f"Paper: {spec['name']} (an analysis)\n"
        f"Current facet: {cur_d['label'] if cur_d else ''} — {cur_d['hint'] if cur_d else ''}\n"
        f"This facet so far (extend, don't repeat): {(cur_d.get('student_words') if cur_d else '') or '(empty)'}\n"
        f"Next facet if you move on: {(nxt['label'] + ' — ' + nxt['hint']) if nxt else 'none left (suggest assembling)'}\n\n"
        + (f"Course material to ground/check against:\n{state.get('cw_excerpt')}\n\n"
           if state.get("cw_excerpt") else "")
        + (f"The analysis so far:\n{_paper_so_far(coach, exclude_key=cur)}\n\n"
           if _paper_so_far(coach, exclude_key=cur) else "")
        + f"Student's answer: {state.get('message') or ''}\n\nReturn ONLY the JSON."
    )
    reply, move_on, words, topic = "", False, "", ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=600, temperature=0.3)
        if isinstance(b, dict):
            move_on = bool(b.get("move_on"))
            words = str(b.get("student_words") or "").strip()
            topic = str(b.get("topic") or "").strip()
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("coach failed: %s", e)
        reply = "Let's stay with this — tell me more, as specifically as you can."

    # Remember the named subject immediately so the coach never later asks what
    # they chose or hallucinates a different work from course-material examples.
    if topic and not (coach.get("piece", {}) or {}).get("topic"):
        coach.setdefault("piece", {})["topic"] = topic[:120]

    # ACCRETE: append this turn's point to the current facet and re-enrich the
    # whole facet paragraph — grounded (RAG) + connected to the prior paragraphs +
    # FAITHFUL (raw words preserved, so enrichment falls back to them if needed).
    if cur_d is not None and words:
        cur_d["student_words"] = _accumulate(cur_d.get("student_words"), words)
        cur_d["captured"] = True
        cur_d["depth"] = max(int(cur_d.get("depth", 0)), int(state.get("depth", 1)))
        try:
            from app.homework.style import writing_samples
            enr = await enrich_answer(
                email=state["email"], section=cur_d["label"],
                answer=cur_d["student_words"],
                section_purpose=cur_d.get("hint") or "",
                paper_text=_paper_so_far(coach, exclude_key=cur),
                course_lms_id=state.get("course_lms_id"),
                assignment_lms_id=state.get("assignment_lms_id"),
                samples=writing_samples(state.get("history") or []))
            cur_d["enriched"] = enr.get("enriched") or cur_d["student_words"]
        except Exception as e:
            logger.debug("enrich failed: %s", e)
            cur_d["enriched"] = cur_d["student_words"]
        if not (coach.get("piece", {}) or {}).get("topic") and cur == keys[0]:
            coach.setdefault("piece", {})["topic"] = cur_d["student_words"][:120]

    # ADVANCE by default — every question gets its own facet paragraph, so the
    # paper builds out section by section. Stay on the SAME facet (to deepen its
    # paragraph next turn) ONLY when the answer was genuinely too thin (depth 0)
    # and the judge agrees more is needed.
    if cur_d is not None and (move_on or int(state.get("depth", 1)) >= 1):
        cur_d["done"] = True
    coach["current"] = _first_open(dims)

    # LIVE MIRROR: rebuild + auto-apply every turn, so the paper grows on the page.
    staged = None
    lb = _live_blocks(coach)
    if lb:
        ops = []
        topic = (coach.get("piece") or {}).get("topic")
        if topic and not coach.get("titled"):
            t = await _coach_title(spec, topic)
            if t:
                ops = [{"type": "set_title", "title": t}]
                coach["titled"] = True
        staged = {"message": f"Building your {spec['name']}", "section_title": "",
                  "blocks": lb, "ops": ops, "new_sources": [],
                  "auto_apply": True, "replace_all": True}
    if not reply:
        reply = "Tell me more — be as specific and concrete as you can."
    return {"coach": coach, "reply": reply, "staged_commit": staged,
            "trace": (state.get("trace") or []) + [f"coach: {'advance' if move_on else 'deepen'} {cur}"]}


async def answer_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    # What the STUDENT has actually told us — their own choices/words. Questions
    # about THEIR deliverable (what's my topic, what song am I analyzing) must be
    # answered from THIS, never from course-material examples (which would invent
    # a different subject than the one they chose).
    piece = coach.get("piece", {}) or {}
    told_bits = []
    if piece.get("topic"):
        told_bits.append(f"Their chosen subject/topic: {piece['topic']}")
    cap = "\n".join(f"  - {d['label']}: {d['student_words']}"
                    for d in coach["dimensions"] if d.get("captured") and d.get("student_words"))
    if cap:
        told_bits.append("What they've told you so far:\n" + cap)
    hist = "\n".join(f"  {h.get('role')}: {str(h.get('content', ''))[:160]}"
                     for h in (state.get("history") or [])[-6:]
                     if h.get("role") in ("user", "assistant") and h.get("content"))
    if hist:
        told_bits.append("Recent conversation:\n" + hist)
    told = "\n\n".join(told_bits)
    system = (
        "/no_think\n" + spec["persona"] + _TUTOR_GUARD +
        "Answer the student's question, then gently return them to the work with "
        "the current question. Do NOT write their deliverable for them. 2-5 "
        "sentences.\n"
        "GROUNDING RULE: for any question about THEIR OWN deliverable — their "
        "topic, their chosen song/work, what they are analysing, what they've "
        "said — answer ONLY from 'WHAT THE STUDENT HAS TOLD YOU' below. NEVER "
        "substitute an example from the course material; the course material is a "
        "method reference, NOT their subject. If they have not yet told you their "
        "subject, say so and ask — never invent one.\n"
        "Output ONLY JSON: {\"reply\": \"...\"}."
    )
    user = (
        f"Current focus: {(cur_d['label'] + ' — ' + cur_d['hint']) if cur_d else 'assembling'}\n\n"
        + (f"WHAT THE STUDENT HAS TOLD YOU:\n{told}\n\n" if told else "WHAT THE STUDENT HAS TOLD YOU: (nothing yet)\n\n")
        + (f"Course material (METHOD reference only — not their subject):\n{state.get('cw_excerpt')}\n\n"
           if state.get("cw_excerpt") else "")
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
    # Don't assemble a near-empty deliverable. Assemble only when essentially all
    # the pieces are built; otherwise keep GUIDING — name how much is left and
    # lead to the next open piece (the guided 'lego' build, not a premature dump).
    total = len(dims)
    open_dims = [d for d in dims if not d.get("captured")]
    enough = len(found) >= max(3, (total * 3 + 4) // 5)   # ~60% of the pieces
    if not found or (open_dims and not enough):
        nxt = open_dims[0] if open_dims else None
        if nxt:
            return {"reply": (f"We've built {len(found)} of {total} pieces so far — let's "
                              f"not assemble a thin report yet. Next piece: **{nxt['label']}** "
                              f"— {nxt['hint']}. What's your take?"),
                    "staged_commit": None,
                    "trace": (state.get("trace") or []) + [f"synthesize: too thin ({len(found)}/{total}), guiding"]}
        return {"reply": "We haven't built enough yet — let's work through a few more "
                "first, then I'll assemble it.", "staged_commit": None,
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


async def run_coach(*, email: str, message: str,
                    history: list[dict], coach_state: dict | None,
                    assignment_lms_id: str | None, course_lms_id: str | None,
                    spec: dict | None = None) -> dict:
    """Run one coaching turn.  Pass the derived `spec` dict (from
    deliverable_spec.coaching_spec_for).  Falls back to a generic,
    deliverable-agnostic spec if none is given.  Returns a run_turn-compatible
    dict plus the updated coach_state to persist."""
    if not isinstance(spec, dict):
        spec = _GENERIC_SPEC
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
