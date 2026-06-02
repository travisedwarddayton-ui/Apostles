"""Parameterised deliverable coaching specs.

Hardcoding a coaching spec per deliverable (Circumstance Report, Music
Industry, …) does not scale to 10k students across every course. This module
DERIVES a coaching spec from the deliverable type + the course's own
concepts — deciding first whether the deliverable is even coach-worthy
(built through guided discovery / construction) versus just drafted, and if
so synthesising the persona, mode, and dimensions.

Synthesised once per (course_lms_id, deliverable_type) and cached on a
content hash, so 10k students sharing a course pay for it once.

A couple of hand-tuned specs are passed to the synthesiser as few-shot
EXEMPLARS to raise quality — they are NOT routing rules and the system works
for any deliverable without them.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLLECTION = "deliverable_spec_cache"
_PROMPT_VERSION = "v5"  # bump on prompt change so cached decisions refresh

# Exemplars shown to the synthesiser to convey the SHAPE of a good spec
# (reflective discovery vs analytical construction). Not routes.
_EXEMPLARS = [
    {"deliverable": "circumstance report (acting/performance)", "mode": "reflective",
     "dimensions": ["the piece", "who you are", "given circumstances", "objective",
                    "obstacle", "stakes", "the moment before", "the arc", "subtext",
                    "your personal connection"]},
    {"deliverable": "music industry structure analysis", "mode": "analytical",
     "dimensions": ["scope", "key players + roles", "the two copyrights",
                    "revenue streams", "how the money flows", "a worked example",
                    "your analysis"]},
]

_SYSTEM = """/no_think
You decide the PEDAGOGY for one course deliverable and, if coached, design its
coaching spec. The decision is principled — do NOT pattern-match on the title.

The principle is WHO SUPPLIES THE INTELLECTUAL CONTENT:
  • "coach" — the content must come from the STUDENT'S OWN discovery,
    judgment, experience, or reflection. A tutor draws it out of them
    dimension by dimension and never writes it for them. Examples: a
    reflection, a response/reaction paper, a report on the student's OWN work
    or process, performance/audition prep, a personal or experiential essay,
    a journal, a portfolio, a self-assessment, a case analysis of the
    student's own choices.
  • "draft" — the deliverable is research or exposition the student wants
    PRODUCED from sources/knowledge; a tutor can draft it for them, grounded
    in and cited to the course materials. Examples: a research/term paper, an
    exam / midterm / take-home essay, a literature review, a lab report, a
    summary, an annotated bibliography, an analytical essay about external
    texts.
The test: must the student be coached to discover their OWN content (coach),
or do they want a well-sourced piece produced (draft)? When genuinely unsure,
prefer "draft" for research/exam/analysis-of-external-material and "coach" for
reflective/personal/about-their-own-work deliverables.

If pedagogy is "draft", return ONLY {"pedagogy": "draft"}.
If pedagogy is "coach", return {"pedagogy": "coach", "spec": {...}} where spec has:
  name: short human title for the deliverable.
  mode: "reflective" (discover the student's own truthful choices) or
        "analytical" (construct an accurate model; correct misconceptions).
  persona: 1-2 sentences describing the STUDENT'S coach for this deliverable,
           written in the SECOND PERSON ('You are a … who helps YOU …'). Refer
           to the learner only as 'you'/'your' — the word 'students' (or 'the
           student'/'learners') must NOT appear. Channel the course's
           discipline and rigor, but the coach is NOT the professor: never
           write 'you are Professor X' or impersonate the instructor.
           Specific, never generic.
  good: short phrase naming what "good" looks like for this deliverable.
  dimensions: 5-11 [key, label, prompt] triples — the ordered facets to coach
        through. key = short snake_case id; label = human title; prompt =
        what to draw out of the student for that facet.
        CRITICAL: dimensions are the analytical facets of the DELIVERABLE'S
        SUBJECT — the work/song/text being analysed and the student's interpretive
        choices about IT (e.g. for a circumstance report: the piece; who you are
        in it; the given circumstances; your objective; the obstacles; your
        tactics). They are NOT about the course's LOGISTICS or the coaching /
        working-session PROCESS. IGNORE any course concept that is class mechanics
        (sessions, workshops, pairings, scheduling, registration, feedback loops,
        room/section assignment, instructional process) — those are how the class
        is RUN, not what the deliverable analyses. NEVER frame a dimension around
        'a moment during coaching', 'your coaching environment', or the student's
        learning journey unless the deliverable is EXPLICITLY a reflection on that
        process. Ground in the course's ANALYTICAL concepts only.
  assemble: 1-2 sentences on how to organise the captured dimensions into the
        final document (substance, not narrative padding).
  bridge: one sentence on what the student does with it next.

Ground it in the course and its concepts. Output ONLY the JSON object."""


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(key: str) -> dict | None:
    try:
        doc = await _coll().find_one({"_id": key})
        if doc:
            return doc.get("result")  # {"coach": bool, "spec": {...}|None}
    except Exception as e:
        logger.debug("deliverable spec cache read failed: %s", e)
    return None


async def _save_cached(key: str, result: dict) -> None:
    try:
        await _coll().update_one(
            {"_id": key}, {"$set": {"result": result,
                                    "created_at": datetime.now(timezone.utc)}},
            upsert=True)
    except Exception as e:
        logger.debug("deliverable spec cache write failed: %s", e)


# Class-MECHANICS markers. The concept extraction surfaces how a course is RUN
# (coaching sessions, workshops, scheduling) alongside what it TEACHES; those
# pollute deliverable-dimension derivation (a "circumstance report" became a
# coaching-process journal). Drop them so the spec grounds in SUBJECT concepts.
# This cleans retrieval noise — the pedagogical choice still stays with the LLM.
_LOGISTICS_MARKERS = (
    "coaching", "session", "workshop", "pairing", "registration", "schedul",
    "room", "coordinat", "meeting", "switching", "attendance", "roster",
    "enrol", "instructional", "feedback loop", "recording", "working session",
)


def _is_class_logistics(name: str) -> bool:
    n = (name or "").lower()
    return any(m in n for m in _LOGISTICS_MARKERS)


def _course_concepts(email: str, course_lms_id: str) -> list[str]:
    if not course_lms_id:
        return []
    try:
        g = get_student_graph(email)
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:COVERS]->(k:LMSConcept) "
            "RETURN k.name AS n ORDER BY coalesce(k.mention_count,1) DESC LIMIT 30",
            {"cid": course_lms_id}).result_set or []
        names = [n for (n,) in rows if n]
        content = [n for n in names if not _is_class_logistics(n)]
        return content[:18]
    except Exception:
        return []


def _normalise_spec(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    dims_in = raw.get("dimensions") or []
    dims: list = []
    for d in dims_in:
        if isinstance(d, (list, tuple)) and len(d) >= 3:
            k, lbl, pr = str(d[0]), str(d[1]), str(d[2])
        elif isinstance(d, dict) and d.get("label"):
            k = str(d.get("key") or d["label"]).strip()
            lbl, pr = str(d["label"]), str(d.get("prompt") or "")
        else:
            continue
        if k and lbl:
            dims.append((k.strip().lower().replace(" ", "_")[:32], lbl.strip(), pr.strip()))
    if len(dims) < 3:
        return None
    mode = raw.get("mode")
    if mode not in ("reflective", "analytical"):
        mode = "reflective"
    return {
        "name": str(raw.get("name") or "Deliverable").strip(),
        "mode": mode,
        "ground": True,
        "persona": str(raw.get("persona") or "").strip()
                   or "You are a coach helping the student build this deliverable from their course materials.",
        "good": str(raw.get("good") or "specific and well-grounded").strip(),
        "dimensions": dims[:11],
        "assemble": str(raw.get("assemble") or
                        "Organise the captured dimensions into clear sections in the student's own words.").strip(),
        "bridge": str(raw.get("bridge") or "Review it and refine.").strip(),
    }


async def coaching_spec_for(*, email: str, deliverable_type: str,
                            course_lms_id: str | None,
                            course_title: str) -> dict | None:
    """Derive a coaching spec for a deliverable, or None if it should just be
    drafted. Cached per (course, deliverable_type)."""
    deliverable_type = (deliverable_type or "").strip()
    if not deliverable_type:
        return None
    concepts = _course_concepts(email, course_lms_id or "")
    excerpts = []
    if course_lms_id:
        try:
            from app.homework.retrieval import course_excerpts
            excerpts = course_excerpts(email=email, course_lms_id=course_lms_id, k=4)
        except Exception:
            excerpts = []
    key_payload = {"v": _PROMPT_VERSION, "cid": course_lms_id or "",
                   "deliverable": deliverable_type.lower(),
                   "concepts": concepts, "excerpts": excerpts}
    key = f"{course_lms_id or 'nocourse'}:{_content_hash(key_payload)}"
    cached = await _load_cached(key)
    if cached is not None:
        return cached.get("spec") if cached.get("coach") else None

    excerpt_block = ("\nExcerpts from the real course material (its actual "
                     "voice/lens):\n" + "\n".join(f"- {e}" for e in excerpts)
                     if excerpts else "")
    user = (
        f"Course: {course_title or '(unknown)'}\n"
        f"Deliverable type: {deliverable_type}\n"
        f"Course concepts: {', '.join(concepts) or '(none indexed)'}\n"
        f"{excerpt_block}\n\n"
        f"Examples of good coach specs (shape only):\n{json.dumps(_EXEMPLARS)}\n\n"
        "Ground the spec in what the material above shows the course is about. "
        "Return ONLY the JSON object."
    )
    result = {"coach": False, "spec": None}
    try:
        b = await chat_json([{"role": "system", "content": _SYSTEM},
                             {"role": "user", "content": user}],
                            max_tokens=1400, temperature=0.3)
        if isinstance(b, dict) and (b.get("pedagogy") == "coach" or b.get("coach")):
            spec = _normalise_spec(b.get("spec") or {})
            if spec:
                result = {"coach": True, "spec": spec, "pedagogy": "coach"}
        else:
            result = {"coach": False, "spec": None, "pedagogy": "draft"}
    except QwenError as e:
        logger.debug("deliverable spec synthesis failed: %s", e)
    await _save_cached(key, result)
    return result["spec"] if result["coach"] else None
