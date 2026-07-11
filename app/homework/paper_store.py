"""Per-assignment paper draft: outline + segment-by-segment approval state.

Student-anchored: ``(:Student {email})-[:HAS_PAPER]->(:PaperDraft
{assignment_lms_id})`` — one paper per assignment, idempotent. The paper grows
segment by segment; each segment carries its own approval status so the writer
only advances past sections the student has approved.

Shape (JSON on the node):
  outline_json  : [{title, intent}]                       (the sections)
  segments_json : [{title, status, blocks, citations,     (parallel to outline)
                    grounding, word_count}]
      status ∈ pending | draft | approved
"""
from __future__ import annotations

import json
import re

_ALLOWED_INLINE = re.compile(r"<[^>]*>")
_BARE_OK = re.compile(r"</?(?:b|strong|i|em|u|br)\s*/?>", re.I)
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _first(res):
    return res.result_set[0] if res and res.result_set else None


def load_paper(email: str, assignment_lms_id: str) -> dict | None:
    g = get_student_graph(email)
    row = _first(g.query(
        """
        MATCH (s:Student {email:$e})-[:HAS_PAPER]->(p:PaperDraft {assignment_lms_id:$aid})
        RETURN p.title, p.course_lms_id, p.outline_json, p.segments_json,
               coalesce(p.scope,'all'), p.updated_at, p.criteria_json, p.parked_json,
               p.criteria_src_hash
        """, {"e": email, "aid": assignment_lms_id}))
    if not row:
        return None
    outline = json.loads(row[2]) if row[2] else []
    segments = json.loads(row[3]) if row[3] else []
    criteria = json.loads(row[6]) if len(row) > 6 and row[6] else []
    parked = json.loads(row[7]) if len(row) > 7 and row[7] else []
    return {"assignment_lms_id": assignment_lms_id, "title": row[0] or "",
            "criteria": criteria, "parked": parked,
            "criteria_src_hash": row[8] if len(row) > 8 else None,
            "course_lms_id": row[1], "outline": outline, "segments": segments,
            "scope": row[4] or "all", "updated_at": row[5]}


def get_or_create_paper(email: str, assignment_lms_id: str,
                        course_lms_id: str | None, title: str) -> dict:
    existing = load_paper(email, assignment_lms_id)
    if existing:
        return existing
    g = get_student_graph(email)
    # Prove the assignment belongs to this student before creating (belt).
    ok = _first(g.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
        "-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid}) RETURN a.lms_id",
        {"e": email, "aid": assignment_lms_id}))
    if not ok:
        raise ValueError("assignment not found for this student")
    now = _now()
    g.query(
        """
        MATCH (s:Student {email:$e})
        MERGE (s)-[:HAS_PAPER]->(p:PaperDraft {assignment_lms_id:$aid})
        ON CREATE SET p.paper_id = $pid, p.title=$title, p.course_lms_id=$cid,
                      p.outline_json='[]', p.segments_json='[]', p.scope='all',
                      p.created_at=$now, p.updated_at=$now
        """,
        {"e": email, "aid": assignment_lms_id, "pid": f"paper-{assignment_lms_id}",
         "title": title, "cid": course_lms_id, "now": now})
    return load_paper(email, assignment_lms_id)


def _save(email: str, assignment_lms_id: str, **fields) -> None:
    g = get_student_graph(email)
    sets = ", ".join(f"p.{k}=${k}" for k in fields)
    params = {"e": email, "aid": assignment_lms_id, "now": _now(), **fields}
    g.query(
        f"MATCH (s:Student {{email:$e}})-[:HAS_PAPER]->(p:PaperDraft {{assignment_lms_id:$aid}}) "
        f"SET {sets}, p.updated_at=$now", params)


def clear_parked(email: str, assignment_lms_id: str) -> None:
    _save(email, assignment_lms_id, parked_json=json.dumps([]))


def save_criteria(email: str, assignment_lms_id: str, criteria: list,
                  src_hash: str | None = None) -> None:
    """Persist the derived requirements criteria (numbered, with provenance)
    plus the hash of the assignment description they were derived FROM — so a
    changed/cleaned prompt makes the cached criteria detectably stale."""
    _save(email, assignment_lms_id, criteria_json=json.dumps(criteria),
          criteria_src_hash=src_hash or "")


def save_outline(email: str, assignment_lms_id: str, outline: list, scope: str = "all") -> dict:
    """Store the outline and (re)initialise the parallel segment slots, keeping
    any already-approved segment whose title still matches."""
    prev = load_paper(email, assignment_lms_id)
    prev_segments = list(prev.get("segments") or []) if prev else []
    prev_by_title = {s.get("title"): s for s in prev_segments}
    matched_titles = set()
    segments = []
    for sec in outline:
        t = sec.get("title") or "Section"
        keep = prev_by_title.get(t)
        # NEVER lose the student's words: carry over any section that matches
        # by title and has either approval or written blocks.
        if keep and (keep.get("status") == "approved" or keep.get("blocks")):
            matched_titles.add(t)
            segments.append(keep)
        else:
            segments.append({"title": t, "status": "pending", "blocks": [],
                             "citations": [], "grounding": "", "word_count": 0})
    # Park the student's writing from sections the new plan dropped, so a
    # replan can never destroy their words — the UI offers them back.
    parked = list(prev.get("parked") or []) if prev else []
    for seg in prev_segments:
        if seg.get("title") in matched_titles or not seg.get("blocks"):
            continue
        text = "\n\n".join(b.get("text", "") for b in seg["blocks"] if b.get("text"))
        if text.strip():
            parked.append({"title": seg.get("title") or "Section", "text": text})
    parked = parked[-12:]
    _save(email, assignment_lms_id,
          outline_json=json.dumps(outline), parked_json=json.dumps(parked), segments_json=json.dumps(segments), scope=scope)
    return load_paper(email, assignment_lms_id)


def save_segment(email: str, assignment_lms_id: str, idx: int, segment: dict,
                 status: str = "draft") -> dict:
    paper = load_paper(email, assignment_lms_id)
    if not paper or idx < 0 or idx >= len(paper["segments"]):
        raise ValueError("bad segment index")
    seg = paper["segments"][idx]
    seg.update({"blocks": segment.get("blocks", []),
                "citations": segment.get("citations", []),
                "grounding": segment.get("grounding", ""),
                "word_count": segment.get("word_count", 0),
                "status": status})
    paper["segments"][idx] = seg
    _save(email, assignment_lms_id, segments_json=json.dumps(paper["segments"]))
    return paper


def save_segment_brief(email: str, assignment_lms_id: str, idx: int, brief: dict,
                       status: str | None = None) -> dict:
    """Persist a Socratic section brief (purpose, questions, readings) without
    touching the student's own blocks. Optionally advance pending → status."""
    paper = load_paper(email, assignment_lms_id)
    if not paper or idx < 0 or idx >= len(paper["segments"]):
        raise ValueError("bad segment index")
    seg = paper["segments"][idx]
    seg["brief"] = brief
    if status and seg.get("status") != "approved":
        seg["status"] = status
    paper["segments"][idx] = seg
    _save(email, assignment_lms_id, segments_json=json.dumps(paper["segments"]))
    return paper


def save_segment_blocks(email: str, assignment_lms_id: str, idx: int, blocks: list) -> dict:
    """Persist student-edited blocks for a section (right-click word edits).
    Keeps the section's status/citations/grounding; only the prose changes.
    Sanitises block shape and recomputes the word count."""
    paper = load_paper(email, assignment_lms_id)
    if not paper or idx < 0 or idx >= len(paper["segments"]):
        raise ValueError("bad segment index")
    clean = []
    for b in blocks or []:
        txt = str(b.get("text") or "").strip()
        if not txt:
            continue
        # rich canvas: keep the student's inline formatting, sanitized to a
        # tiny allowlist (b/strong/i/em/u/br, bare tags only) — anything else,
        # attributes included, is stripped so innerHTML round-trips safely
        html = str(b.get("html") or "")
        html = _ALLOWED_INLINE.sub(lambda m: m.group(0)
                                   if _BARE_OK.fullmatch(m.group(0)) else "", html).strip()
        row = {"type": "heading", "level": int(b.get("level", 2) or 2), "text": txt} \
            if b.get("type") == "heading" else {"type": "paragraph", "text": txt}
        if html and html != txt:
            row["html"] = html
        clean.append(row)
    seg = paper["segments"][idx]
    seg["blocks"] = clean
    seg["word_count"] = sum(len(b["text"].split()) for b in clean if b["type"] == "paragraph")
    paper["segments"][idx] = seg
    _save(email, assignment_lms_id, segments_json=json.dumps(paper["segments"]))
    return paper


def set_segment_status(email: str, assignment_lms_id: str, idx: int, status: str) -> dict:
    paper = load_paper(email, assignment_lms_id)
    if not paper or idx < 0 or idx >= len(paper["segments"]):
        raise ValueError("bad segment index")
    paper["segments"][idx]["status"] = status
    _save(email, assignment_lms_id, segments_json=json.dumps(paper["segments"]))
    return paper
