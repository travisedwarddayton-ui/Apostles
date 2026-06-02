"""Student voice model — learn HOW a student writes, to condition the VOICE of
generated prose (enrichment, prediction, synthesis) so the paper sounds like
THEM, not generic.

Discipline: this shapes voice ONLY. It is never a source of facts — the grounding
contract + faithfulness gate still govern what is asserted. A style profile makes
the same grounded content read in the student's register, person, and rhythm.

Derived from the student's own verbatim words (their chat messages / captured
answers), cached per STUDENT (their voice is consistent) and refreshed as more
writing accrues — content-hash keyed in Mongo, like the deliverable spec cache.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLLECTION = "style_profiles"
_PROMPT_VERSION = "v1"
_MIN_SAMPLE_CHARS = 60     # below this we don't have enough to model a voice


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


def writing_samples(messages: list[dict], *, max_n: int = 14) -> list[str]:
    """The student's OWN words from a chat history — real sentences they wrote,
    not one-word answers. The corpus the voice is modelled from."""
    out = []
    for m in messages or []:
        if m.get("role") != "user":
            continue
        t = " ".join(str(m.get("content") or "").split())
        if len(t) >= 12:          # skip trivial one-word turns
            out.append(t)
    return out[-max_n:]


def _key(email: str, samples: list[str]) -> str:
    blob = _PROMPT_VERSION + "|" + email + "|" + "\n".join(samples)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _default_profile() -> dict:
    return {"voice": "", "register": "mixed", "person": "first",
            "sentence_length": "medium", "traits": [], "thin": True}


async def get_style_profile(email: str, samples: list[str]) -> dict:
    """A compact voice profile for the student, cached + refreshed as they write.
    Returns a thin default when there isn't enough of their writing yet."""
    samples = [s for s in (samples or []) if s and s.strip()]
    if sum(len(s) for s in samples) < _MIN_SAMPLE_CHARS:
        return _default_profile()
    key = _key(email, samples)
    try:
        doc = await _coll().find_one({"_id": key})
        if doc and doc.get("profile"):
            return doc["profile"]
    except Exception as e:
        logger.debug("style cache read failed: %s", e)
    system = (
        "/no_think\n"
        "You model a writer's VOICE from samples of their own words, so future "
        "prose can be written to sound like them. Capture HOW they write, not "
        "what they write about. Output ONLY JSON: {\"voice\":\"<1-2 sentences a "
        "ghostwriter could follow: register, rhythm, attitude>\", \"register\":"
        "\"formal|casual|mixed\", \"person\":\"first|second|third|mixed\", "
        "\"sentence_length\":\"short|medium|long\", \"traits\":[\"<2-4 concrete "
        "habits: contractions, rhetorical questions, concrete examples, hedging, "
        "etc.>\"]}"
    )
    user = "Writing samples (the student's own words):\n" + "\n".join(f"- {s}" for s in samples) \
        + "\n\nReturn ONLY the JSON."
    profile = _default_profile()
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=300, temperature=0.2)
        if isinstance(b, dict) and b.get("voice"):
            profile = {
                "voice": str(b.get("voice") or "").strip(),
                "register": str(b.get("register") or "mixed").strip().lower(),
                "person": str(b.get("person") or "first").strip().lower(),
                "sentence_length": str(b.get("sentence_length") or "medium").strip().lower(),
                "traits": [str(t).strip() for t in (b.get("traits") or []) if str(t).strip()][:4],
                "thin": False,
            }
    except QwenError as e:
        logger.debug("style synthesis failed: %s", e)
        return profile
    try:
        await _coll().update_one({"_id": key},
                                 {"$set": {"profile": profile, "email": email,
                                           "created_at": datetime.now(timezone.utc)}},
                                 upsert=True)
    except Exception as e:
        logger.debug("style cache write failed: %s", e)
    return profile


def style_directive(profile: dict | None, *, register: str = "college-level academic") -> str:
    """A prompt directive that writes in the deliverable's REGISTER while echoing
    the student's voice. Their voice supplies PERSPECTIVE and personal angle — not
    casual register: a college paper must read at a college level, not as chat.
    Works even with a thin profile (still enforces the register)."""
    base = (f"\nREGISTER: write polished, {register} prose — precise and scholarly. "
            "Do NOT use slang, casual fillers ('yeah', 'like', 'you know'), "
            "conversational openers, or chatty fragments.\n")
    if not profile or profile.get("thin") or not profile.get("voice"):
        return base
    return base + (
        "VOICE: keep the student's PERSPECTIVE and personal angle so it reads as "
        f"THEIR thinking — {profile['voice']} Preserve their first-person honesty, "
        "emphasis, and the connections they draw, but ELEVATE the diction to the "
        "register above; do NOT reproduce their casual phrasing. Never change or "
        "invent facts to fit the voice.\n"
    )
