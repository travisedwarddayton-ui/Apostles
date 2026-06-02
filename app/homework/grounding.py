"""The grounding contract — the ONE place generative homework nodes get their
facts, and the ONE wrapper that makes them assert only what they can ground.

Systemic fix for the hallucination class (thesis inventing "digital sampling",
the coach renaming a song, evidence gathering chess): every generative node was
an independent, ungrounded LLM call. Here, a node:

  1. assembles its Source-of-Truth via `gather_grounding` — the student's own
     words (highest authority) + coursework + web research; nothing ad hoc;
  2. generates through `grounded_generate`, which injects those sources, binds
     the model to assert ONLY what they support (and to use the student's words
     verbatim for names/titles), and then VERIFIES the output against them
     (see faithfulness.py).

Enforcement (D4): on a persistent unfaithful verdict the caller downgrades to an
honest "I can't ground X" — it never commits fabricated content. In the lifecycle
kernels this plugs into the existing generate→evaluate(gate)→refine→commit loop:
the verdict is part of the gate.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Authority order — the student's own statements outrank everything; web is last.
_AUTHORITY = {"student": 3, "coursework": 2, "known_work": 2, "web": 1}


def _sid(kind: str, key: str) -> str:
    prefix = {"student": "said", "coursework": "cw", "web": "web", "known_work": "kw"}.get(kind, "src")
    return f"{prefix}-{hashlib.md5((kind + '|' + (key or '')).encode()).hexdigest()[:8]}"


@dataclass(frozen=True)
class Source:
    id: str
    kind: str            # "student" | "coursework" | "web" | "known_work"
    title: str
    text: str            # the groundable content (student's exact words / chunk / snippet)
    url: str = ""
    score: float = 0.0

    @property
    def authority(self) -> int:
        return _AUTHORITY.get(self.kind, 0)

    def as_dict(self) -> dict:
        """A source record for the doc's source/citation pipeline."""
        kind_type = {"coursework": "course_material", "web": "web",
                     "known_work": "book", "student": "note"}.get(self.kind, "web")
        return {"id": self.id, "type": kind_type, "title": self.title,
                "authors": [], "container": self.url, "url": self.url,
                "year": "", "excerpt": (self.text or "")[:300]}


def student_source(text: str, *, title: str = "their stated choice") -> Source:
    """Wrap a student-stated fact (verbatim) as a highest-authority Source."""
    t = " ".join((text or "").split())
    return Source(id=_sid("student", t.lower()), kind="student", title=title, text=t)


@dataclass
class Grounding:
    query: str
    sources: list[Source] = field(default_factory=list)
    vocab: list = field(default_factory=list)   # course's domain terms (LMSConcept)

    def student(self) -> list[Source]:
        return [s for s in self.sources if s.kind == "student"]

    def ids(self) -> set[str]:
        return {s.id for s in self.sources}

    def by_id(self) -> dict[str, Source]:
        return {s.id: s for s in self.sources}

    def corpus_text(self) -> str:
        """All groundable text, normalised — the membership universe the fast
        faithfulness check tests entities against."""
        return _norm(" \n ".join(s.text for s in self.sources))

    def context_block(self, *, limit_chars: int = 2600) -> str:
        if not self.sources:
            return "(no sources found)"
        ordered = sorted(self.sources, key=lambda s: (-s.authority, -s.score))
        lines, said = [], [s for s in ordered if s.kind == "student"]
        if said:
            lines.append("WHAT THE STUDENT TOLD YOU (verbatim — highest authority, "
                         "use their exact words for any name/title):")
            lines += [f"  [{s.id}] {s.text}" for s in said]
            lines.append("")
        rest = [s for s in ordered if s.kind != "student"]
        if rest:
            lines.append("RETRIEVED SOURCES (cite by id; assert only what these support):")
            for s in rest:
                tag = {"coursework": "course", "web": "web", "known_work": "work"}.get(s.kind, s.kind)
                lines.append(f"  [{s.id} · {tag}] {s.title}: {(s.text or '')[:240]}")
        if self.vocab:
            lines.append("")
            lines.append("PREFERRED COURSE VOCABULARY (use these terms where they "
                         "genuinely fit — match the paper to the course's language): "
                         + ", ".join(self.vocab[:18]))
        out = "\n".join(lines)
        return out[:limit_chars]


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


# ─────────────────────────────────────────────────────────────────────────
# assemble the source of truth
# ─────────────────────────────────────────────────────────────────────────
async def _coursework(email, query, course_lms_id, assignment_lms_id, k) -> list[Source]:
    try:
        _ctx, cites = await ground(email=email, query=query,
                                   assignment_lms_id=assignment_lms_id,
                                   course_lms_id=course_lms_id, top_k=k)
    except Exception as e:
        logger.debug("grounding coursework failed: %s", e)
        return []
    out: list[Source] = []
    for c in cites or []:
        title = (c.get("material_title") or "course material").strip()
        out.append(Source(id=_sid("coursework", (c.get("chunk_id") or title)),
                          kind="coursework", title=title,
                          text=(c.get("preview") or c.get("text") or "").strip(),
                          score=float(c.get("score") or 0.0)))
    return out


async def _web(query, k) -> list[Source]:
    try:
        from app.homework.cite_finder import web_search
        hits = await web_search(query, max_results=k)
    except Exception as e:
        logger.debug("grounding web failed: %s", e)
        return []
    out: list[Source] = []
    for h in hits:
        if not h.get("snippet"):
            continue
        out.append(Source(id=_sid("web", h.get("url") or h.get("title")),
                          kind="web", title=h.get("title") or "web source",
                          text=h.get("snippet") or "", url=h.get("url") or "",
                          score=0.3))
    return out


# Class-mechanics markers — concepts that describe how the course is RUN, not
# what it teaches. They pollute paper vocabulary ("like a working session"), so
# they're filtered out of the suggested terms.
_LOGISTICS_MARKERS = (
    "coaching", "session", "workshop", "pairing", "registration", "schedul",
    "room", "coordinat", "meeting", "switching", "attendance", "roster",
    "enrol", "instructional", "feedback loop", "recording", "working session",
)


def _is_logistics(name: str) -> bool:
    n = (name or "").lower()
    return any(m in n for m in _LOGISTICS_MARKERS)


def course_vocabulary(email: str, course_lms_id: str | None, like: str, k: int = 15) -> list[str]:
    """The course's domain TERMS (LMSConcept via COVERS), ranked by overlap with
    the query so generators prefer RELEVANT vocabulary. This is how the paper is
    matched to the course's language — it flows to every grounded node. Class
    logistics are filtered out so they're never suggested as paper vocabulary."""
    if not course_lms_id:
        return []
    try:
        from app.neo4j_driver import get_student_graph
        rows = get_student_graph(email).query(
            "MATCH (c:LMSCourse {lms_id:$c})-[:COVERS]->(k:LMSConcept) RETURN k.name",
            {"c": course_lms_id}).result_set or []
    except Exception as e:
        logger.debug("vocab fetch failed: %s", e)
        return []
    names = [r[0] for r in rows if r and r[0] and not _is_logistics(r[0])]
    toks = {w for w in _norm(like).split() if len(w) > 3}
    ranked = sorted(names, key=lambda n: (-len(toks & set(_norm(n).split())), len(n)))
    return ranked[:k]


async def gather_grounding(*, email: str, query: str,
                           student_facts: Optional[list[Source]] = None,
                           course_lms_id: str | None = None,
                           assignment_lms_id: str | None = None,
                           want_web: bool = True, always_web: bool = False,
                           include_vocab: bool = True, k: int = 6) -> Grounding:
    """The single grounding entry point. Authority order: student facts →
    coursework (cascade lives in retrieval.ground) → web research, plus the
    course's preferred VOCABULARY (so every generator matches the course's
    language). Web fires when coursework is thin OR always_web (a course can be
    thick with general material yet cover nothing about the subject)."""
    sources: list[Source] = list(student_facts or [])
    cw = await _coursework(email, query, course_lms_id, assignment_lms_id, k)
    sources += cw
    cw_chars = sum(len(s.text) for s in cw)
    if want_web and (always_web or cw_chars < 500):
        sources += await _web(query, k)
    # dedup by id, keep highest authority/score
    best: dict[str, Source] = {}
    for s in sources:
        if s.id not in best or (s.authority, s.score) > (best[s.id].authority, best[s.id].score):
            best[s.id] = s
    vocab = course_vocabulary(email, course_lms_id, query) if include_vocab else []
    return Grounding(query=query, sources=list(best.values()), vocab=vocab)


# ─────────────────────────────────────────────────────────────────────────
# constrained generation under the contract
# ─────────────────────────────────────────────────────────────────────────
GROUNDING_RULE = (
    "\nGROUNDING CONTRACT (binding):\n"
    "• Assert ONLY facts supported by the SOURCES below. Do not state a specific "
    "name, title, work, technique, figure, date, or event unless a source "
    "supports it.\n"
    "• Use the STUDENT'S exact words for their stated choices/names/titles — never "
    "rename, 'correct', translate, or invent a different one. Expand an obvious "
    "abbreviation faithfully (e.g. 'hwy to hell' = 'Highway to Hell'), never into "
    "a different title.\n"
    "• If a fact you need is in NO source, do NOT state it — say what's missing "
    "and ask, or make a claim the sources DO support.\n"
    "• Tag each factual claim with the source it rests on as [[s:ID]] using the "
    "ids shown (these tags are internal; they are stripped before display).\n"
)

_STAG = re.compile(r"\[\[s:([^\]]+)\]\]")
# Strip ANY internal grounding tag from display — the intended [[s:ID]] form AND
# the variants the model sometimes emits by copying a source's display label,
# e.g. [[cw-56f74685 · course]]. Real document citations ([[cite:ID]]) are
# preserved. (A model citing as [[cw-.. · course]] leaked into a student's paper.)
_STRIP = re.compile(r"\[\[(?!cite:)[^\]]*\]\]")


def strip_stags(text: str) -> str:
    """Remove internal grounding tags from user-facing text (keeps [[cite:ID]])."""
    out = _STRIP.sub("", text or "")
    return re.sub(r"\s{2,}", " ", out).replace(" .", ".").replace(" ,", ",").strip()


def cited_ids(text: str) -> set[str]:
    return {m.strip() for m in _STAG.findall(text or "")}


@dataclass
class GroundedResult:
    data: dict
    verdict: object             # FaithfulnessVerdict
    grounding: Grounding
    used_web: bool = False

    def clean(self, key: str, default: str = "") -> str:
        """A user-facing field with grounding tags stripped."""
        return strip_stags(str(self.data.get(key) or default))


async def grounded_generate(*, system: str, user: str, grounding: Grounding,
                            factual_keys: list[str], schema_hint: str = "",
                            sensitivity: str = "normal",
                            judge: bool = False,
                            max_tokens: int = 600, temperature: float = 0.3) -> GroundedResult:
    """Generate under the grounding contract, then verify faithfulness.

    `factual_keys` are the output keys whose values are factual claims to check
    (e.g. ["thesis"], ["reply"]). `judge` runs the LLM faithfulness judge in
    addition to the deterministic fast check (use on commits / thesis — D2).
    The CALLER decides what to do with an un-ok verdict (refine or downgrade);
    this function never commits anything."""
    from app.homework.faithfulness import check_faithfulness
    sys = system + GROUNDING_RULE
    usr = user + "\n\nSOURCES:\n" + grounding.context_block() + "\n\n" + (schema_hint or "Return ONLY the JSON.")
    data: dict = {}
    try:
        b = await chat_json([{"role": "system", "content": sys},
                             {"role": "user", "content": usr}],
                            max_tokens=max_tokens, temperature=temperature)
        if isinstance(b, dict):
            data = b
    except QwenError as e:
        logger.warning("grounded_generate failed: %s", e)
    # Check on the TAGGED text (so dangling-tag detection works), THEN strip the
    # internal tags from the data values that callers will display/store.
    checked = " ".join(str(data.get(k2) or "") for k2 in factual_keys).strip()
    verdict = await check_faithfulness(checked, grounding, mode="judge" if judge else "fast")
    for k2, v in list(data.items()):
        if isinstance(v, str):
            data[k2] = strip_stags(v)
    return GroundedResult(data=data, verdict=verdict, grounding=grounding)
