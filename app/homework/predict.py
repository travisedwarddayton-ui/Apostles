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

import logging
import math
import re

from app.homework.faithfulness import check_faithfulness
from app.homework.grounding import (GROUNDING_RULE, gather_grounding,
                                     strip_stags, student_source)
from app.homework.style import get_style_profile, style_directive, writing_samples
from app.qwen import QwenError, chat_logprobs

logger = logging.getLogger(__name__)


def _confidence(mean_logprob: float) -> float:
    """Geometric-mean per-token probability ∈ (0,1] — higher = the model is more
    certain this is what comes next under the conditioning. 0.0 when unavailable."""
    if not mean_logprob:
        return 0.0
    return round(min(1.0, math.exp(mean_logprob)), 3)


async def predict_continuation(*, email: str, context: str = "", section: str = "",
                               section_purpose: str = "", paper_text: str = "",
                               course_lms_id: str | None = None,
                               assignment_lms_id: str | None = None,
                               samples: list[str] | None = None) -> dict:
    """Predict the next 2-4 sentences in the student's voice, grounded + faithful.
    Returns {suggestion, confidence, faithful, unsupported}. Empty suggestion when
    it can't be grounded faithfully (never a fabricated prediction)."""
    # Continuation only: never cold-predict from nothing — a student's free choice
    # (which song, which memory) isn't predictable, and predicting it blind just
    # fabricates from the corpus. Suggest only when there's something to continue.
    if not (context or "").strip() and not (paper_text or "").strip():
        return {"suggestion": "", "confidence": 0.0, "faithful": True, "unsupported": []}
    g = await gather_grounding(email=email, query=(section + " " + context)[:400],
                               course_lms_id=course_lms_id,
                               assignment_lms_id=assignment_lms_id, want_web=False)
    # The student's OWN already-written prose is ground truth by authorship: a
    # continuation echoes premises THEY introduced (the song they're analysing,
    # their thesis), and those must not read as fabrications. Fold context + the
    # paper so far into the source-of-truth as highest-authority student sources.
    for own in (paper_text, context):
        if own and own.strip():
            g.sources.append(student_source(own[:1500], title="the student's draft so far"))
    samp = list(samples or []) + ([context] if context else [])
    profile = await get_style_profile(email, samp)
    system = (
        "/no_think\nYou CONTINUE the student's writing — predict the next 2-3 "
        "sentences they would write next, advancing the paper. Output ONLY the "
        "continuation prose (no preamble, no JSON)."
        + style_directive(profile) + GROUNDING_RULE)
    user = (f"Section: {section}" + (f" — {section_purpose}" if section_purpose else "") + "\n"
            f"The paper so far:\n{(paper_text or '(empty)')[:1500]}\n\n"
            + (f"Continue directly from: \"...{context[-240:]}\"\n\n" if context else "")
            + f"SOURCES:\n{g.context_block()}\n\nWrite ONLY the next 2-3 sentences.")
    try:
        text, mean_lp = await chat_logprobs(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=180, temperature=0.4)
    except QwenError as e:
        logger.debug("predict failed: %s", e)
        return {"suggestion": "", "confidence": 0.0, "faithful": True, "unsupported": []}
    text = strip_stags(text).strip()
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
