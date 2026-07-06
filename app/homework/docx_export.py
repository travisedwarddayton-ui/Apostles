"""Structured blocks → a real Microsoft Word .docx.

The same block list that drives the in-browser editor and the live
preview is rendered here into a genuine .docx so the student can hand
the file in.  No template file — we build the document programmatically
so it always matches whatever the agent + student produced.

Blocks (v2):
    {type: heading|paragraph|bullet|number|quote, level?, text}
Inline markup inside `text`: **bold**, *italic*, and [[cite:ID|loc]]
citation tokens.  Citations are expanded with the document's chosen
style and a bibliography is appended automatically.
"""

from __future__ import annotations

import io
import re
from typing import Iterable

from datetime import date

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

from app.homework.citation_engine import (
    bibliography_entry, bibliography_title, cited_ids, expand_tokens,
    normalize_source,
)

# Inline tokeniser: **bold**, *italic*, plain.
_INLINE = re.compile(r"(\*\*.+?\*\*|\*.+?\*)")


def _clean_level(block: dict) -> int:
    try:
        lvl = int(block.get("level") or 1)
    except (TypeError, ValueError):
        lvl = 1
    return max(1, min(3, lvl))


def _add_runs(paragraph, text: str) -> None:
    """Render inline **bold** / *italic* markup into Word runs."""
    if not text:
        return
    for piece in _INLINE.split(text):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**") and len(piece) > 4:
            paragraph.add_run(piece[2:-2]).bold = True
        elif piece.startswith("*") and piece.endswith("*") and len(piece) > 2:
            paragraph.add_run(piece[1:-1]).italic = True
        else:
            paragraph.add_run(piece)


def _block_para(doc, block: dict, *, by_id: dict, style: str):
    text = expand_tokens((block.get("text") or "").strip(), by_id, style)
    btype = (block.get("type") or "paragraph").lower()
    if not text:
        doc.add_paragraph("")
        return
    if btype == "heading":
        doc.add_heading(text, level=_clean_level(block))
        return
    if btype == "bullet":
        p = doc.add_paragraph(style="List Bullet")
    elif btype == "number":
        p = doc.add_paragraph(style="List Number")
    elif btype == "quote":
        try:
            p = doc.add_paragraph(style="Quote")
        except KeyError:
            p = doc.add_paragraph()
    else:
        p = doc.add_paragraph()
    _add_runs(p, text)


def _today_str() -> str:
    try:
        return date.today().strftime("%B %d, %Y").replace(" 0", " ")
    except Exception:
        return ""


def _enable_line_numbers(section, count_by: int = 1) -> None:
    """Continuous, REAL Word line numbering on a section (not a visual fake)."""
    ln = OxmlElement("w:lnNumType")
    ln.set(qn("w:countBy"), str(count_by))
    ln.set(qn("w:restart"), "continuous")
    ln.set(qn("w:distance"), "454")
    section._sectPr.append(ln)


def _title_page(doc, *, title: str, author: str, meta: dict, course: str) -> None:
    def centered(text: str, *, size: int = 13, bold: bool = False, before: int = 0):
        for _ in range(before):
            doc.add_paragraph("")
        if not text:
            return
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(text)
        r.font.size = Pt(size)
        r.bold = bold

    centered(title or "Untitled", size=22, bold=True, before=8)
    # Only emit fields we genuinely have. Institution/course/date carry the same
    # sensible defaults the editor shows; instructor stays OFF unless filled in
    # (never a fabricated "[Instructor]" placeholder in the handed-in file).
    institution = (meta.get("institution") or "").strip() or "New York University"
    course_val = (meta.get("course") or "").strip() or (course or "").strip()
    instructor = (meta.get("instructor") or "").strip()
    date_val = (meta.get("date") or "").strip() or _today_str()
    centered(author, before=8)
    centered(institution)
    centered(course_val)
    centered(instructor)
    centered(date_val, before=2)


def _contents_page(doc, blocks: list) -> bool:
    heads = [b for b in blocks
             if isinstance(b, dict) and (b.get("type") or "").lower() == "heading"]
    if not heads:
        return False
    doc.add_heading("Contents", level=1)
    n = 0
    for b in heads:
        label = re.sub(r"\[\[cite:[^\]]+\]\]", "", (b.get("text") or "")).strip()
        if not label:
            continue
        p = doc.add_paragraph()
        if _clean_level(b) >= 3:
            p.paragraph_format.left_indent = Pt(24)
            p.add_run(label)
        else:
            n += 1
            p.add_run(f"{n}.  {label}")
    return True


def build_docx(*, title: str, blocks: Iterable[dict],
               sources: Iterable[dict] | None = None,
               style: str = "mla", title_meta: dict | None = None,
               author: str = "", course: str = "") -> bytes:
    """Render blocks into .docx bytes as a formatted college paper: a title
    page, a contents page, the cited body with real Word line numbering, and
    the bibliography."""
    blocks = list(blocks or [])
    style = (style or "mla").lower()
    meta = title_meta or {}
    by_id = {s["id"]: normalize_source(s)
             for s in (sources or []) if s and s.get("id")}

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Georgia"
    normal.font.size = Pt(11)

    # ── Title page (section 1) ──────────────────────────────────────────
    _title_page(doc, title=(title or "").strip(), author=author, meta=meta, course=course)

    # ── Contents on its own page (only when there are headings) ─────────
    if any(isinstance(b, dict) and (b.get("type") or "").lower() == "heading" for b in blocks):
        doc.add_section(WD_SECTION.NEW_PAGE)
        _contents_page(doc, blocks)

    # ── Body on its own page, with continuous line numbers ──────────────
    doc.add_section(WD_SECTION.NEW_PAGE)
    _enable_line_numbers(doc.sections[-1])
    for block in blocks:
        if isinstance(block, dict):
            _block_para(doc, block, by_id=by_id, style=style)

    # ── Bibliography ────────────────────────────────────────────────────
    ids = cited_ids(blocks) or list(by_id.keys())
    entries = [by_id[i] for i in ids if i in by_id]
    if entries:
        doc.add_page_break()
        doc.add_heading(bibliography_title(style), level=1)
        # Alphabetise by author/title for the reference list.
        from app.homework.citation_engine import _sort_key
        for src in sorted(entries, key=_sort_key):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Pt(18)
            p.paragraph_format.first_line_indent = Pt(-18)  # hanging indent
            _add_runs(p, bibliography_entry(src, style))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
