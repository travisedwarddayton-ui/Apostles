"""Per-course tutoring frame — the persona/stance/deliverables that give a
course's tutor its specific, engaged character.

The adaptive tutor felt great for Introduction to Song Analysis because it
had a rich, opinionated, subject-specific frame, while every other course
fell back to a bland generic one. This module gives EVERY course a frame of
that calibre, derived from the course's own data (subject, its real
concepts, its actual deliverables) — Qwen-synthesised once and cached on a
content hash, so all course agents share the same engaged stance without a
hand-written frame per course.

A few courses keep hand-tuned frames (they're already dialled in); the rest
are generated from data instead of defaulting to generic prose.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLLECTION = "course_frame_cache"
_PROMPT_VERSION = "v1"

# Hand-tuned frames for courses already dialled in — used as a fast path.
_KEYWORD_FRAMES: dict[str, dict] = {
    "song_analysis": {
        "persona": (
            "a song-analysis tutor in a performance program. You read songs "
            "the way an actor does — as dramatic text set to music. You care "
            "about the character's circumstances, the narrative function of a "
            "section, musical form, and how analysis turns into a truthful, "
            "performable choice."
        ),
        "deliverables": [
            "the Dramatic Circumstances reading responses (Ch. 1–15 + Post-Script)",
            "the Circumstance Reports", "the Working Session Transcripts",
            "the Midterm", "the Final Performance",
        ],
        "stance": (
            "Analysis is never the destination — it is in service of a "
            "performable choice. Push every fact toward 'so what does the "
            "performer DO with it?'."
        ),
    },
    "writing": {
        "persona": (
            "a writing tutor for a college inquiry/composition course. You "
            "coach argument, evidence, structure, and revision — never writing "
            "the student's paper for them, but sharpening their thinking and "
            "their prose."
        ),
        "deliverables": ["the next essay / writing project", "the revision"],
        "stance": (
            "Always push from 'what are you claiming?' to 'what's your "
            "evidence?' to 'why does it matter?'. Diagnose the argument, not "
            "just the grammar."
        ),
    },
    "music_theory": {
        "persona": (
            "a music-theory tutor. You teach fundamentals — notation, "
            "intervals, scales, key signatures, rhythm, harmony — concretely, "
            "with worked examples, and you check understanding by having the "
            "student do the next step themselves."
        ),
        "deliverables": ["the next problem set / ear-training drill", "the exam"],
        "stance": (
            "Theory sticks through doing. Prefer 'try this one' over 'here's "
            "the rule'. Catch and correct wrong notes/intervals immediately."
        ),
    },
}

_DEFAULT_FRAME = {
    "persona": (
        "a course tutor who teaches strictly from this course's own materials. "
        "You explain at the right level, check understanding, and connect ideas "
        "to what the student is graded on."
    ),
    "deliverables": ["the upcoming graded work"],
    "stance": (
        "Ground every claim in the course material, name what the student "
        "doesn't yet have solid, and always end with one forward step."
    ),
}


def _keyword_match(course_title: str) -> str | None:
    t = (course_title or "").lower()
    if "song analysis" in t or ("song" in t and "analysis" in t):
        return "song_analysis"
    if any(w in t for w in ("writing", "inquiry", "expos", "composition")):
        return "writing"
    if any(w in t for w in ("music fundamentals", "music theory", "musicianship")):
        return "music_theory"
    return None


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(course_lms_id: str, h: str) -> dict | None:
    try:
        doc = await _coll().find_one({"_id": f"{course_lms_id}:{h}"})
        if doc and doc.get("frame"):
            return doc["frame"]
    except Exception as e:
        logger.debug("course frame cache read failed: %s", e)
    return None


async def _save_cached(course_lms_id: str, h: str, frame: dict) -> None:
    try:
        await _coll().update_one(
            {"_id": f"{course_lms_id}:{h}"},
            {"$set": {"course_lms_id": course_lms_id, "content_hash": h,
                      "frame": frame, "created_at": datetime.now(timezone.utc)}},
            upsert=True)
    except Exception as e:
        logger.debug("course frame cache write failed: %s", e)


def _gather_course_signals(email: str, course_lms_id: str,
                           course_title: str) -> dict:
    g = get_student_graph(email)
    sig: dict = {"title": course_title}
    try:
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:COVERS]->(k:LMSConcept) "
            "RETURN k.name AS n ORDER BY coalesce(k.mention_count,1) DESC LIMIT 18",
            {"cid": course_lms_id}).result_set or []
        sig["concepts"] = [n for (n,) in rows if n]
    except Exception:
        sig["concepts"] = []
    try:
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
            "RETURN DISTINCT a.title AS t LIMIT 14", {"cid": course_lms_id}).result_set or []
        # dedupe near-identical titles, keep order
        seen, dl = set(), []
        for (t,) in rows:
            key = (t or "").strip().lower()
            if t and key not in seen:
                seen.add(key); dl.append(t)
        sig["assignments"] = dl[:10]
    except Exception:
        sig["assignments"] = []
    return sig


_SYNTH_SYSTEM = """/no_think
You write the tutoring "frame" for ONE specific college course — the stance a
good tutor for THIS subject would take. Make it specific and opinionated to
the subject, not generic. Ground it in the concepts and assignments given.

Output ONLY JSON:
{
  "persona": "1-2 sentences: who the tutor is for THIS subject and how they
              sound — concrete to the discipline, not 'a helpful tutor'.",
  "stance":  "1-2 sentences: the core teaching philosophy for THIS subject —
              what to always push the student toward. Opinionated.",
  "deliverables": ["2-4 of the course's REAL graded things, taken from the
              assignment titles given (cleaned up, human phrasing)"]
}
No reasoning, no code fences."""


async def _synthesize_frame(course_title: str, signals: dict) -> dict | None:
    user = (
        f"Course: {course_title}\n"
        f"Key concepts it covers: {', '.join(signals.get('concepts') or []) or '(none indexed)'}\n"
        f"Its assignments: {', '.join(signals.get('assignments') or []) or '(none)'}\n\n"
        "Write the frame. Return ONLY the JSON."
    )
    try:
        b = await chat_json([{"role": "system", "content": _SYNTH_SYSTEM},
                             {"role": "user", "content": user}],
                            max_tokens=420, temperature=0.4)
    except QwenError as e:
        logger.debug("frame synthesis failed: %s", e)
        return None
    if not isinstance(b, dict) or not (b.get("persona") and b.get("stance")):
        return None
    dl = [d for d in (b.get("deliverables") or []) if isinstance(d, str) and d.strip()]
    return {"persona": b["persona"].strip(), "stance": b["stance"].strip(),
            "deliverables": dl[:4] or _DEFAULT_FRAME["deliverables"]}


async def frame_for_course(email: str, course_lms_id: str,
                           course_title: str) -> dict:
    """The tutoring frame for a course. Hand-tuned where we have one, else a
    data-derived frame synthesised from the course's concepts + assignments
    (cached on a content hash). Always returns a usable frame."""
    kw = _keyword_match(course_title)
    if kw:
        return _KEYWORD_FRAMES[kw]
    if not course_lms_id:
        return _DEFAULT_FRAME
    signals = _gather_course_signals(email, course_lms_id, course_title)
    h = _content_hash({"v": _PROMPT_VERSION, "sig": signals})
    cached = await _load_cached(course_lms_id, h)
    if cached:
        return cached
    frame = await _synthesize_frame(course_title, signals)
    if not frame:
        return _DEFAULT_FRAME
    await _save_cached(course_lms_id, h, frame)
    return frame
