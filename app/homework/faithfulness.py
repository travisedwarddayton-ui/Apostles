"""The faithfulness invariant: output ⊑ Source-of-Truth.

Every factual assertion a generative node makes must be entailed by a source in
its grounding (or be the student's own words). Two tiers, cheap-first:

  · fast (deterministic, every turn) — catches the high-precision fabrications:
      - a [[s:ID]] tag that references no real source (dangling), and
      - a QUOTED title/work that appears in no source and not in the student's
        words (this is what catches the coach's invented "Hurt Like Hell" and the
        coursework-example "Girl Crazy").
  · judge (LLM, on commits + thesis — D2) — catches semantic fabrications the
    fast check can't see (e.g. the thesis's un-quoted "digital sampling"). Content-
    hash cached so repeated identical checks are free.

The verdict is advisory data; enforcement (refine or downgrade, never commit —
D4) is the caller's, inside the kernel gate.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field

from app.homework.grounding import Grounding, _norm, cited_ids
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


@dataclass
class FaithfulnessVerdict:
    faithful: bool
    unsupported: list[str] = field(default_factory=list)
    mode: str = "fast"

    def ok(self) -> bool:
        return self.faithful


# A quoted span beginning with a capital — i.e. a named work/title the model is
# asserting (song, book, album, musical). High-precision fabrication signal.
_QUOTED = re.compile(r"['\"“”‘’*]([A-Z][^'\"“”‘’*]{1,70})['\"“”‘’*]")


def _quoted_titles(text: str) -> list[str]:
    out, seen = [], set()
    for m in _QUOTED.findall(text or ""):
        t = m.strip().strip(".,;:")
        if len(t) < 2 or _norm(t) in seen:
            continue
        seen.add(_norm(t))
        out.append(t)
    return out


def _fast(text: str, grounding: Grounding) -> list[str]:
    unsupported: list[str] = []
    ids = grounding.ids()
    for sid in cited_ids(text):
        if sid not in ids:
            unsupported.append(f"[[s:{sid}]] (dangling source id)")
    corpus = grounding.corpus_text()
    for title in _quoted_titles(text):
        # supported if the title text appears anywhere in the grounding corpus
        # (which includes the student's verbatim words)
        if _norm(title) not in corpus:
            unsupported.append(f'"{title}" (named work not in any source)')
    return unsupported


_JUDGE_CACHE: dict[str, FaithfulnessVerdict] = {}
_JUDGE_CACHE_MAX = 512


async def _judge(text: str, grounding: Grounding) -> FaithfulnessVerdict:
    key = hashlib.md5((text + "||" + "|".join(sorted(grounding.ids()))).encode()).hexdigest()
    if key in _JUDGE_CACHE:
        return _JUDGE_CACHE[key]
    system = (
        "/no_think\n"
        "You check a student's writing for FABRICATED FACTS about the subject — "
        "nothing else. Given OUTPUT and SOURCES, list ONLY concrete, checkable "
        "factual claims that are SPECIFIC ATTRIBUTES of the named subject and that "
        "NO source supports and that are likely FALSE — e.g. 'X uses digital "
        "sampling', 'X was recorded in 1971', 'the song quotes Beethoven', a "
        "named work/person/album/date the subject didn't actually involve.\n"
        "Do NOT flag (these are ALWAYS fine):\n"
        "• the author's THESIS, argument, interpretation, or analysis — a thesis "
        "is a NEW claim and is SUPPOSED to be original, not found in a source;\n"
        "• thematic / evaluative / analytical language (reflects, suggests, "
        "embodies, amplifies, functions as, conveys, explores);\n"
        "• the subject's own name, or general statements true of the field;\n"
        "• anything the student themselves stated.\n"
        "Only a fabricated CONCRETE FACT counts. If there are none, return empty. "
        'Output ONLY JSON: {"unsupported": ["<the fabricated factual claim>", ...]}.'
    )
    user = (f"SOURCES:\n{grounding.context_block()}\n\nOUTPUT:\n{text[:1800]}\n\n"
            "Return ONLY the JSON.")
    unsupported: list[str] = []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=400, temperature=0.0)
        if isinstance(b, dict):
            unsupported = [str(x) for x in (b.get("unsupported") or []) if str(x).strip()]
    except QwenError as e:
        logger.warning("faithfulness judge failed: %s", e)
        # fail OPEN on judge error (don't block the turn on an infra hiccup);
        # the fast check still applies.
        return FaithfulnessVerdict(True, [], "judge")
    v = FaithfulnessVerdict(not unsupported, unsupported, "judge")
    if len(_JUDGE_CACHE) < _JUDGE_CACHE_MAX:
        _JUDGE_CACHE[key] = v
    return v


async def check_faithfulness(text: str, grounding: Grounding, *, mode: str = "fast") -> FaithfulnessVerdict:
    """Verify output ⊑ grounding. `mode='judge'` adds the LLM semantic check on
    top of the deterministic fast check (use on commits + thesis)."""
    if not (text or "").strip():
        return FaithfulnessVerdict(True, [], mode)
    fast_unsupported = _fast(text, grounding)
    if mode != "judge":
        return FaithfulnessVerdict(not fast_unsupported, fast_unsupported, "fast")
    judged = await _judge(text, grounding)
    combined = list(dict.fromkeys(fast_unsupported + judged.unsupported))
    return FaithfulnessVerdict(not combined, combined, "judge")
