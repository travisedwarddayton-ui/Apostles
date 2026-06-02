"""Predictive co-writing (B) — suggest the next 2-4 sentences the STUDENT would
write, biased toward tokens THEY would choose.

L1 (conditioning): condition Qwen on the student's voice (style profile + their
    writing samples) + the grounded context (sources + course vocabulary) + the
    paper so far. That shifts the token distribution toward their phrasing of
    grounded content.
L2 (confidence): chat_logprobs returns the mean per-token logprob of the
    continuation — the proxy for 'how high-probability these tokens are under the
    conditioning'. Surface only confident, faithful suggestions.

Discipline: a prediction is a SUGGESTION (accept / edit / reject — never auto-
inserted, D4) and stays inside the grounding contract — it predicts their
PHRASING of grounded content, never invents facts.

evaluate_predictor() measures this against the student's REAL writing: predict
each held-out turn from the prior conversation, score the overlap. That's the
empirical answer to 'would the student choose this'.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re

from app.homework.faithfulness import check_faithfulness
from app.homework.grounding import (GROUNDING_RULE, Grounding, gather_grounding,
                                     strip_stags, student_source)
from app.homework.style import get_style_profile, style_directive, writing_samples
from app.qwen import QwenError, chat_logprobs

logger = logging.getLogger(__name__)

# Retrieval (Voyage embed + graph/vector lookup) is ~2.0s and DOMINATES the
# suggestion latency — the LLM itself is ~0.15s. The relevant material is the
# assignment's course material, which is STABLE across the whole doc session — so
# cache it per (student, course, assignment), NOT per question. Pre-warmed on doc
# open (before any question), so even the first suggestion is a sub-second hit.
# In-flight fetches are shared, so a pre-warm and a suggest never double up.
_GROUND_CACHE: dict[tuple, Grounding] = {}
_GROUND_ORDER: list[tuple] = []
_GROUND_INFLIGHT: dict[tuple, "asyncio.Future"] = {}
_GROUND_MAX = 256


async def _base_grounding(*, email, query, course_lms_id, assignment_lms_id) -> Grounding:
    key = (email, course_lms_id or "", assignment_lms_id or "")
    cached = _GROUND_CACHE.get(key)
    if cached is not None:
        return cached
    inflight = _GROUND_INFLIGHT.get(key)
    if inflight is not None:
        return await inflight                       # share the in-flight fetch
    fut = asyncio.ensure_future(
        gather_grounding(email=email, query=(query or "")[:400],
                         course_lms_id=course_lms_id,
                         assignment_lms_id=assignment_lms_id, want_web=False))
    _GROUND_INFLIGHT[key] = fut
    try:
        g = await fut
    finally:
        _GROUND_INFLIGHT.pop(key, None)
    _GROUND_CACHE[key] = g
    _GROUND_ORDER.append(key)
    if len(_GROUND_ORDER) > _GROUND_MAX:
        _GROUND_CACHE.pop(_GROUND_ORDER.pop(0), None)
    return g


def _confidence(mean_logprob: float) -> float:
    """Geometric-mean per-token probability ∈ (0,1] — higher = the model is more
    certain this is what comes next under the conditioning. 0.0 when unavailable."""
    if not mean_logprob:
        return 0.0
    return round(min(1.0, math.exp(mean_logprob)), 3)


# A PROGRESSIVE posture: every suggestion advances the paper toward completion by
# asserting a claim — it never hedges or narrates the writing process. This is both
# instructed in the prompt and enforced here as a backstop.
_POSTURE = (
    "\nPOSTURE — write to ADVANCE the paper toward completion: state a CONCRETE, "
    "confident analytical claim or observation and commit to it. NEVER hedge or "
    "narrate the writing process — do NOT write 'I'm still working on', 'I think I "
    "need to', 'I'm trying to', 'I'm exploring', 'I'm not sure', 'I still have to', "
    "'I want to figure out', 'I haven't decided'. Decide, and say the point.\n")

# Hedging / process-meta openers that pull AWAY from a finished paper.
_HEDGE = re.compile(
    r"(?i)(i['’]?m\s+(?:still\s+)?(?:working|trying|figuring|exploring|thinking|learning|unsure)"
    r"|i\s+(?:think|believe)\s+i\s+(?:need|have|want|should)\s+to"
    r"|i\s+(?:still\s+)?(?:need|have|want|plan|hope|aim|intend)\s+to\s+(?:figure|work|think|explore|decide|connect|understand|consider)"
    r"|i['’]?m\s+not\s+(?:sure|certain)|i\s+still\s+(?:need|have)\s+to"
    r"|i['’]?m\s+in\s+the\s+process|i\s+guess|i\s+haven['’]?t\s+(?:quite\s+)?(?:figured|decided|worked))")


def _strip_hedging(text: str) -> str:
    """Backstop: cut any hedging / process-meta clause so a suggestion can't trail
    into 'I think I need to…'. Keeps the assertive part; drops a sentence that is
    only hedging."""
    out = []
    for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        m = _HEDGE.search(s)
        if m:
            s = s[:m.start()].strip().rstrip(",;:—–- ").strip()
            if len(s.split()) < 3:
                continue
            if not re.search(r"[.!?…]$", s):
                s += "."
        if s.strip():
            out.append(s.strip())
    return " ".join(out).strip()


def _trim_reply(text: str, *, max_words: int = 32) -> str:
    """Keep a SHORT autocomplete-sized suggestion: at most ~2 sentences and a word
    cap. A chat answer ghost must fit the input — not be a 3-paragraph essay."""
    text = _strip_hedging((text or "").strip().strip('"'))
    sents = re.split(r"(?<=[.!?])\s+", text)
    text = " ".join(sents[:2]).strip()
    words = text.split()
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(",;:") + "…"
    return text


def prewarm_grounding(*, email, question, course_lms_id, assignment_lms_id) -> None:
    """Fire-and-forget: warm the grounding cache for the question the student is
    about to answer (the coach's latest message), so even the FIRST suggestion is
    fast. Retrieval is Voyage+graph (no GPU), so it won't contend with the coder."""
    if not (question or "").strip():
        return

    async def _w():
        try:
            await _base_grounding(email=email, query=question,
                                  course_lms_id=course_lms_id,
                                  assignment_lms_id=assignment_lms_id)
        except Exception as e:
            logger.debug("grounding pre-warm failed: %s", e)
    try:
        import asyncio
        asyncio.get_running_loop().create_task(_w())
    except RuntimeError:
        pass


async def predict_continuation(*, email: str, context: str = "", question: str = "",
                               conversation: str = "",
                               section: str = "", section_purpose: str = "",
                               paper_text: str = "",
                               course_lms_id: str | None = None,
                               assignment_lms_id: str | None = None,
                               samples: list[str] | None = None) -> dict:
    """Suggest the student's next words for the CHAT answer box — SHORT, in their
    own natural voice, grounded + faithful. Two modes:
      • continuation — they've started typing (`context`): finish the thought.
      • reply — the box is empty but the coach asked a `question`: offer a brief
        first-person reply they can accept and edit (a blank-page primer).
    Returns {suggestion, confidence, faithful, unsupported}; empty when it can't be
    grounded faithfully (never a fabricated suggestion)."""
    context = (context or "").strip()
    question = (question or "").strip()
    # Need SOMETHING to condition on — typed text, the paper, or a question to
    # answer. Never cold-predict a student's free choice from nothing.
    if not context and not (paper_text or "").strip() and not question:
        return {"suggestion": "", "confidence": 0.0, "faithful": True, "unsupported": []}
    # Ground on the QUESTION (stable across keystrokes) so the cache hits while the
    # student types one answer; fall back to section/typed text only if no question.
    qbase = question or section or context
    base = await _base_grounding(email=email, query=qbase,
                                 course_lms_id=course_lms_id,
                                 assignment_lms_id=assignment_lms_id)
    # The student's OWN words are ground truth by authorship — fold the typed text +
    # paper in per-call (cheap) WITHOUT mutating the cached base grounding.
    extra = [student_source(own[:1500], title="the student's draft so far")
             for own in (paper_text, context) if own and own.strip()]
    g = Grounding(query=qbase, sources=list(base.sources) + extra, vocab=base.vocab)
    samp = list(samples or []) + ([context] if context else [])
    profile = await get_style_profile(email, samp)
    voice = style_directive(profile, register="the student's OWN natural, conversational "
                            "voice — match how they actually write here; do NOT elevate or "
                            "formalise (the academic polish happens later, not now)")
    if context:
        system = (
            "/no_think\nYou are an inline autocomplete in a chat box. CONTINUE the "
            "student's half-typed sentence with a SHORT phrase — at most one short "
            "sentence — that flows directly from their words and LANDS a definite "
            "analytical point. Output ONLY the continuation (no preamble, no quotes, "
            "no restating their text)."
            + _POSTURE + voice + GROUNDING_RULE)
        user = (f"They are answering: {question or section}\n"
                + (f"SOURCES (for accuracy only):\n{g.context_block()}\n\n" if g.sources else "")
                + f"Their text so far: \"{context[-240:]}\"\n\nWrite ONLY the short, assertive continuation.")
    else:
        system = (
            "/no_think\nThe coach asked the student a question and the answer box is "
            "empty. Suggest a SHORT first-person reply (1-2 sentences) that makes a "
            "CONCRETE analytical CLAIM answering the question and advancing the paper "
            "— a point they've decided on, in their own voice, grounded in their "
            "materials, never inventing facts. Output ONLY the reply (no preamble, "
            "no quotes)."
            + _POSTURE + voice + GROUNDING_RULE)
        user = ((f"The conversation so far:\n{conversation}\n\n" if (conversation or '').strip() else "")
                + f"The coach just asked: {question}\n"
                + (f"The paper so far:\n{paper_text[:800]}\n\n" if (paper_text or '').strip() else "")
                + (f"SOURCES (for accuracy only):\n{g.context_block()}\n\n" if g.sources else "")
                + "Write ONLY the short, assertive first-person reply that states a claim and fits the conversation.")
    try:
        # continuation needs only a short phrase (snappier); a reply gets a bit more.
        text, mean_lp = await chat_logprobs(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=(34 if context else 90), temperature=0.4)
    except QwenError as e:
        logger.debug("predict failed: %s", e)
        return {"suggestion": "", "confidence": 0.0, "faithful": True, "unsupported": []}
    text = _trim_reply(strip_stags(text))
    if not text:
        return {"suggestion": "", "confidence": 0.0, "faithful": True, "unsupported": []}
    verdict = await check_faithfulness(text, g, mode="judge")
    return {"suggestion": text if verdict.ok() else "",
            "confidence": _confidence(mean_lp), "faithful": verdict.ok(),
            "unsupported": verdict.unsupported}


# ─────────────────────────────────────────────────────────────────────────
# evaluation — does it predict the student's ACTUAL choices?
# ─────────────────────────────────────────────────────────────────────────
def _jaccard(a: str, b: str) -> float:
    wa = {w for w in re.findall(r"[a-z]{3,}", (a or "").lower())}
    wb = {w for w in re.findall(r"[a-z]{3,}", (b or "").lower())}
    if not wa or not wb:
        return 0.0
    return round(len(wa & wb) / len(wa | wb), 3)


async def evaluate_predictor(*, email: str, history: list[dict],
                             course_lms_id: str | None = None,
                             assignment_lms_id: str | None = None,
                             max_turns: int = 5) -> dict:
    """Held-out next-turn prediction over a REAL conversation: for each substantive
    student turn, predict it from the PRIOR turns and score the word overlap with
    what they actually wrote. The empirical proxy for prediction quality (the live
    metric is acceptance rate). Returns {avg_overlap, avg_confidence, n, results}."""
    user_idx = [i for i, m in enumerate(history or [])
                if m.get("role") == "user" and len(str(m.get("content") or "")) >= 25]
    results = []
    for i in user_idx[-max_turns:]:
        prior = history[:i]
        actual = str(history[i]["content"])
        paper = "\n".join(f"{h.get('role')}: {str(h.get('content') or '')[:200]}"
                          for h in prior[-6:])
        pred = await predict_continuation(
            email=email, context=paper[-240:], paper_text=paper,
            course_lms_id=course_lms_id, assignment_lms_id=assignment_lms_id,
            samples=writing_samples(prior))
        results.append({"actual": actual[:90], "predicted": (pred["suggestion"] or "")[:90],
                        "overlap": _jaccard(pred["suggestion"], actual),
                        "confidence": pred["confidence"]})
    n = len(results)
    return {
        "avg_overlap": round(sum(r["overlap"] for r in results) / n, 3) if n else 0.0,
        "avg_confidence": round(sum(r["confidence"] for r in results) / n, 3) if n else 0.0,
        "n": n, "results": results,
    }
