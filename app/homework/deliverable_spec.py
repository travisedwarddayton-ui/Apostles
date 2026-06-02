"""Analytical coaching specs — ONE general process for any paper.

Every paper is an ANALYSIS: the student picks a subject and is guided to
analyse it, facet by facet, in their own voice, grounded in the course
material. There is no per-deliverable-type branching, no reflective-vs-
analytical mode, no coach-vs-draft fork — those were overfit rules. This
module DERIVES the analytical FACETS of a paper from the deliverable + the
course's own concepts, generically, so it scales to any paper / 10k students.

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
_PROMPT_VERSION = "v6"  # bump on prompt change so cached decisions refresh

# Exemplars shown to the synthesiser to convey the SHAPE of a good analytical
# spec — the facets are about the SUBJECT, not the deliverable's genre. Not routes.
_EXEMPLARS = [
    {"deliverable": "song analysis", "subject": "a song the student chose",
     "dimensions": ["the song & your angle", "rhythm & tempo", "instrumentation & texture",
                    "harmony & the riff", "lyrics & theme", "form & structure",
                    "the effect it creates & why (your claim)"]},
    {"deliverable": "music industry structure analysis", "subject": "a market/segment",
     "dimensions": ["scope & your angle", "key players + roles", "the two copyrights",
                    "revenue streams", "how the money flows", "a worked example",
                    "your overall claim"]},
]

_SYSTEM = """/no_think
You design the coaching spec for building ONE paper as an ANALYSIS of a subject.
EVERY paper is an analysis: the student chooses a subject and you guide them to
analyse it, facet by facet, in their OWN voice, grounded in the course material.
There is no other mode — not reflection, not a research dump. Even a "reflection"
or "report" is the student analysing their subject (which may be their own work).

Return {"spec": {...}} where spec has:
  name: short human title for the paper.
  persona: 1-2 sentences describing the STUDENT'S coach, written in the SECOND
        PERSON ('You are a … who helps YOU analyse …'). Refer to the learner only
        as 'you'/'your' — never 'students'/'the student'. Channel the course's
        discipline and rigor, but you are NOT the professor: never impersonate the
        instructor. Specific, never generic.
  good: short phrase naming what a strong, specific ANALYTICAL point looks like here.
  dimensions: 5-9 [key, label, prompt] triples — the ordered ANALYTICAL FACETS of
        the SUBJECT to work through. Each facet is something the student forms ONE
        specific, grounded claim about (e.g. for a song: its rhythm/tempo;
        instrumentation; harmony/riff; lyrics & theme; form; the effect it creates
        and why). key = short snake_case id; label = human SECTION title; prompt =
        the analytical question that draws out their point for that facet.
        The FIRST facet establishes the subject and the student's angle; the LAST
        crystallises the overall claim / significance.
        Derive the facets from the SUBJECT + the course's analytical concepts —
        NEVER from class logistics (sessions, scheduling, registration, rooms) or
        the coaching/working-session PROCESS. Facets analyse the subject, not the
        student's learning journey.
  assemble: 1-2 sentences on organising the facet-paragraphs into one coherent
        analysis (substance, not narrative padding).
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
    return {
        "name": str(raw.get("name") or "Analysis").strip(),
        "mode": "analytical",   # one process: every paper is an analysis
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
    """Derive the analytical coaching spec for a paper. ONE general process —
    every paper is an analysis, so this always returns a spec (never None /
    'draft'). Cached per (course, deliverable_type)."""
    # No deliverable_type yet (fresh doc, pre-mold) → still an analysis paper.
    deliverable_type = (deliverable_type or "").strip() or "analysis paper"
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
    # Always an analytical coach spec; the generic analytical spec is the floor
    # if synthesis fails or under-produces — never fall through to "no process".
    spec = None
    try:
        b = await chat_json([{"role": "system", "content": _SYSTEM},
                             {"role": "user", "content": user}],
                            max_tokens=1400, temperature=0.3)
        if isinstance(b, dict):
            spec = _normalise_spec(b.get("spec") or b)
    except QwenError as e:
        logger.debug("deliverable spec synthesis failed: %s", e)
    if not spec:
        from app.homework.deliverable_coach import _GENERIC_SPEC
        spec = dict(_GENERIC_SPEC)
    result = {"coach": True, "spec": spec, "pedagogy": "coach"}
    await _save_cached(key, result)
    return spec
