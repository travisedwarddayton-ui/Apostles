"""Segment-by-segment paper writer API.

Flow (human-in-the-loop, one approval gate per section):
  POST /paper/{aid}/start                → ensure a PaperDraft + generate outline
  POST /paper/{aid}/outline              → (re)generate the outline
  POST /paper/{aid}/segment/{idx}        → write ONE section (grounded prose),
                                           status=draft; body {feedback?} to revise
  POST /paper/{aid}/segment/{idx}/approve→ mark the section approved
  GET  /paper/{aid}                      → full paper state (outline + segments)
  GET  /paper/{aid}/export.docx          → assemble approved sections → .docx

Every read/write is Student-anchored (see paper_store). Grounding is Populi-
native and spans all the student's courses by default.
"""
from __future__ import annotations

import io
import logging

from fastapi import APIRouter, HTTPException, Request, Response

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.homework.paper_grounding import build_bibliography, context_block, retrieve_grounding
from app.homework.paper_segment_graph import run_segment
from app.homework import paper_store as store

logger = logging.getLogger(__name__)
router = APIRouter()


def _email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _assignment(email: str, aid: str) -> dict | None:
    g = get_student_graph(email)
    r = g.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid})
        RETURN a.title, coalesce(a.description,''), c.lms_id, c.code
        """, {"e": email, "aid": aid})
    if not r.result_set:
        return None
    t, d, cid, code = r.result_set[0]
    return {"title": t or "Assignment", "requirements": d or "",
            "course_lms_id": cid, "course_code": code or ""}


async def generate_outline(email: str, asg: dict, scope: str) -> list:
    from app.qwen import chat_json, QwenError
    q = f'{asg["title"]} {asg["requirements"]}'.strip()
    passages = retrieve_grounding(email, q, scope=scope,
                                  course_lms_id=asg["course_lms_id"], k=6)
    ctx = context_block(passages)
    sys = ('/no_think Output ONLY a JSON object {"sections":[{"title":"...","intent":"..."}]}. '
           "Design a focused academic paper outline for the assignment: 5–7 sections "
           "including an introduction and a conclusion. Each section needs a specific "
           "title and a one-sentence intent describing what it argues or covers. Base it "
           "on the assignment and the course passages; do not invent sources.")
    user = (f'Assignment: "{asg["title"]}"\nRequirements: {asg["requirements"] or "(none provided)"}'
            f'\n\nCourse passages (for grounding the topics):\n{ctx or "(none retrieved)"}'
            f'\n\nProduce the outline JSON.')
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=700, temperature=0.3)
    except QwenError as e:
        raise HTTPException(503, f"outline model unavailable: {e}")
    sections = [{"title": (s.get("title") or "").strip(),
                 "intent": (s.get("intent") or "").strip()}
                for s in (out.get("sections") or []) if (s.get("title") or "").strip()]
    if not sections:
        raise HTTPException(502, "outline generation returned no sections")
    return sections[:8]


def _prior_summary(paper: dict, idx: int) -> str:
    bits = []
    for s in paper["segments"][:idx]:
        if s.get("status") == "approved" and s.get("blocks"):
            first = next((b["text"] for b in s["blocks"] if b.get("type") == "paragraph"), "")
            bits.append(f'{s["title"]}: {first[:160]}')
    return " | ".join(bits)


@router.post("/paper/{aid}/start")
async def start_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    scope = (body or {}).get("scope", "all")
    paper = store.get_or_create_paper(email, aid, asg["course_lms_id"], asg["title"])
    if not paper.get("outline"):
        outline = await generate_outline(email, asg, scope)
        paper = store.save_outline(email, aid, outline, scope=scope)
    return {"assignment": asg, **paper}


@router.post("/paper/{aid}/outline")
async def regen_outline(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    scope = (body or {}).get("scope", "all")
    store.get_or_create_paper(email, aid, asg["course_lms_id"], asg["title"])
    outline = await generate_outline(email, asg, scope)
    paper = store.save_outline(email, aid, outline, scope=scope)
    return {"assignment": asg, **paper}


@router.post("/paper/{aid}/segment/{idx}")
async def write_segment(aid: str, idx: int, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    paper = store.load_paper(email, aid)
    if not paper or idx < 0 or idx >= len(paper["outline"]):
        raise HTTPException(400, "Bad section index")
    try:
        body = await request.json()
    except Exception:
        body = {}
    feedback = (body or {}).get("feedback", "")
    section = paper["outline"][idx]
    result = await run_segment(
        email=email, assignment_title=asg["title"], requirements=asg["requirements"],
        section_title=section["title"], section_intent=section.get("intent", ""),
        prior_summary=_prior_summary(paper, idx), scope=paper.get("scope", "all"),
        course_lms_id=asg["course_lms_id"], feedback=feedback)
    paper = store.save_segment(email, aid, idx, result, status="draft")
    return {"index": idx, "segment": paper["segments"][idx],
            "grounding": result.get("grounding"), "critique": result.get("critique")}


@router.post("/paper/{aid}/segment/{idx}/approve")
async def approve_segment(aid: str, idx: int, request: Request):
    email = _email(request)
    try:
        paper = store.set_segment_status(email, aid, idx, "approved")
    except ValueError:
        raise HTTPException(400, "Bad section index")
    return {"index": idx, "segments": paper["segments"]}


_SPAN_ACTIONS = {
    "rephrase": "Rewrite the SELECTED TEXT in different words with the same meaning, "
                "keeping the academic register and roughly the same length.",
    "summarise": "Condense the SELECTED TEXT to its essential point — noticeably briefer, "
                 "same scholarly register.",
    "expand": "Develop the SELECTED TEXT with more depth, specificity and reasoning (a few "
              "sentences), staying on-topic and grounded in the sources.",
    "connect": "Rewrite the SELECTED TEXT so it connects the point to a relevant source — weave "
               "in ONE source and cite it inline in parentheses using the EXACT label shown with "
               "that source. Use ONLY the provided sources; never invent one.",
}


@router.post("/paper/{aid}/rewrite-span")
async def rewrite_span(aid: str, request: Request):
    """Right-click word/phrase edit: rephrase | summarise | expand | connect.
    The patristic corpus is ALWAYS folded into the model's context (hard rule);
    for 'connect' the student's course material + Fathers are the citable sources."""
    email = _email(request)
    asg = _assignment(email, aid)
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = (body.get("action") or "").strip()
    span = (body.get("span") or "").strip()
    paragraph = (body.get("paragraph") or "").strip()
    if action not in _SPAN_ACTIONS:
        raise HTTPException(400, "unknown action")
    if not span:
        raise HTTPException(400, "no text selected")
    from app.qwen import chat, QwenError
    from app.patristics.context import patristic_overlay
    pquery = f"{span} {(asg or {}).get('title','')}".strip()
    # HARD RULE: patristic_data is contextualised into every generation.
    pat_block, _pat = await patristic_overlay(pquery, k=4)
    src_block = pat_block
    if action == "connect":
        passages = retrieve_grounding(email, pquery, scope="all",
                                      course_lms_id=(asg or {}).get("course_lms_id"), k=6)
        course_ctx = context_block(passages)
        src_block = "\n\n".join(b for b in (course_ctx, pat_block) if b)
    sys = ("/no_think You are editing part of a student's academic paper. " + _SPAN_ACTIONS[action] +
           " Return ONLY the replacement text for the selected text — no quotation marks, no "
           "preamble, no labels, no markdown fences. Keep the student's voice. Never fabricate "
           "facts or citations.")
    user = [f'SELECTED TEXT:\n"""{span[:1500]}"""']
    if paragraph and paragraph != span:
        user.append(f"\nIt sits inside this paragraph (context only — do not rewrite the rest):\n{paragraph[:1800]}")
    if action == "connect":
        user.append("\nSOURCES you may cite (use the exact label in parentheses):\n"
                     + (src_block[:2600] or "(no sources retrieved — do NOT invent one; "
                        "rephrase to invite a source instead)"))
    elif src_block:
        user.append(f"\nReference context you may draw on if genuinely relevant (cite with its exact label if used):\n{src_block[:1400]}")
    user.append("\nReturn the replacement text now.")
    try:
        out = await chat([{"role": "system", "content": sys},
                          {"role": "user", "content": "\n".join(user)}],
                         max_tokens=520, temperature=0.4)
    except QwenError as e:
        raise HTTPException(503, f"editor model unavailable: {e}")
    result = (out or "").strip().strip('"').strip()
    return {"action": action, "span": span, "result": result}


@router.put("/paper/{aid}/segment/{idx}/blocks")
async def save_segment_blocks(aid: str, idx: int, request: Request):
    """Persist student-edited prose for a section (after a right-click edit)."""
    email = _email(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    blocks = body.get("blocks")
    if not isinstance(blocks, list):
        raise HTTPException(400, "blocks (list) required")
    try:
        paper = store.save_segment_blocks(email, aid, idx, blocks)
    except ValueError:
        raise HTTPException(400, "bad section index")
    return {"index": idx, "segment": paper["segments"][idx]}


@router.get("/paper/{aid}")
async def get_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper started for this assignment")
    return {"assignment": asg, "bibliography": build_bibliography(paper["segments"]), **paper}


@router.get("/paper/{aid}/export.docx")
async def export_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper to export")
    from docx import Document
    doc = Document()
    doc.add_heading(asg["title"] if asg else (paper.get("title") or "Paper"), level=0)
    any_content = False
    for seg in paper["segments"]:
        if seg.get("status") != "approved" or not seg.get("blocks"):
            continue
        for b in seg["blocks"]:
            txt = (b.get("text") or "").strip()
            if not txt:
                continue
            if b.get("type") == "heading":
                doc.add_heading(txt, level=min(3, max(1, b.get("level", 2))))
            else:
                doc.add_paragraph(txt)
            any_content = True
    if not any_content:
        raise HTTPException(400, "No approved sections to export yet")
    bib = build_bibliography(paper["segments"])
    if bib:
        doc.add_heading("Bibliography", level=1)
        for entry in bib:
            doc.add_paragraph(entry)
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    fname = ((asg or {}).get("title") or "paper").replace('"', "")[:80] + ".docx"
    return Response(
        content=buf.read(),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/paper/{aid}/export.pdf")
async def export_paper_pdf(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper to export")
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from xml.sax.saxutils import escape as _esc

    styles = getSampleStyleSheet()
    title_st = ParagraphStyle("PTitle", parent=styles["Title"], fontName="Times-Bold", fontSize=17, spaceAfter=18)
    h_st = ParagraphStyle("PH", parent=styles["Heading2"], fontName="Times-Bold", fontSize=13, spaceBefore=14, spaceAfter=6)
    body_st = ParagraphStyle("PBody", parent=styles["BodyText"], fontName="Times-Roman", fontSize=11.5,
                             leading=17, alignment=TA_JUSTIFY, spaceAfter=10, firstLineIndent=22)
    bib_st = ParagraphStyle("PBib", parent=body_st, firstLineIndent=0, leftIndent=22, spaceAfter=7)

    story = [Paragraph(_esc((asg or {}).get("title") or paper.get("title") or "Paper"), title_st)]
    any_content = False
    for seg in paper["segments"]:
        if seg.get("status") != "approved" or not seg.get("blocks"):
            continue
        for b in seg["blocks"]:
            txt = (b.get("text") or "").strip()
            if not txt:
                continue
            story.append(Paragraph(_esc(txt), h_st if b.get("type") == "heading" else body_st))
            any_content = True
    if not any_content:
        raise HTTPException(400, "No approved sections to export yet")
    bib = build_bibliography(paper["segments"])
    if bib:
        story.append(Spacer(1, 12))
        story.append(Paragraph("Bibliography", h_st))
        for entry in bib:
            story.append(Paragraph(_esc(entry), bib_st))

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=letter, topMargin=1 * inch, bottomMargin=1 * inch,
                      leftMargin=1 * inch, rightMargin=1 * inch).build(story)
    buf.seek(0)
    fname = ((asg or {}).get("title") or "paper").replace('"', "")[:80] + ".pdf"
    return Response(content=buf.read(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})
