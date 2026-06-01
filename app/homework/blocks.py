"""Shared document primitives for the homework writing graphs.

Block/op normalisation, document rendering, and coursework-source grouping —
relocated here from the (now removed) doc_graph monolith so the lifecycle,
drafting, coach, and citation graphs can share them without depending on a
dead module.
"""

from __future__ import annotations

import hashlib
import uuid

_BLOCK_TYPES = {"heading", "paragraph", "bullet", "number", "quote"}
_OP_TYPES = {"set_title", "set_style", "rename_section", "add_section",
             "remove_section", "reorder"}


def _doc_to_text(blocks: list[dict]) -> str:
    if not blocks:
        return "(the document is empty)"
    lines: list[str] = []
    for i, b in enumerate(blocks):
        text = (b.get("text") or "").strip()
        if (b.get("type") or "paragraph") == "heading":
            lvl = b.get("level") or 1
            lines.append(f"[{i}] H{lvl}: {text}")
        else:
            lines.append(f"[{i}] ¶: {text}")
    return "\n".join(lines)


def _framework_summary(fw: dict | None) -> str:
    """Compact rendering of the molding framework so writing follows the plan
    (sections + their acceptance bar + grounding)."""
    if not fw or not isinstance(fw, dict):
        return ""
    lines: list[str] = []
    if fw.get("objective"):
        lines.append(f"Paper objective: {fw['objective']}")
    deliv = (fw.get("deliverable") or {}).get("deliverable_type")
    if deliv:
        lines.append(f"Deliverable: {deliv}")
    for i, s in enumerate(fw.get("sections") or []):
        bits = [f"  {i+1}. {s.get('title','')}"]
        if s.get("purpose"):
            bits.append(f"— {s['purpose']}")
        lines.append(" ".join(bits))
        if s.get("acceptance"):
            lines.append("     done when: " + "; ".join(s["acceptance"][:3]))
        if s.get("grounding"):
            lines.append("     ground in: " + ", ".join(s["grounding"][:4]))
    if fw.get("open_questions"):
        lines.append("Open questions: " + " | ".join(fw["open_questions"][:4]))
    return "\n".join(lines)


def _normalise_blocks(raw) -> list[dict]:
    """Coerce a model's block array into the canonical shape + assign ids.
    Preserves inline markup (**bold**, *italic*, [[cite:ID]]) in `text`."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for b in raw:
        if not isinstance(b, dict):
            continue
        text = (b.get("text") or "").strip()
        if not text:
            continue
        btype = (b.get("type") or "paragraph").lower()
        if btype not in _BLOCK_TYPES:
            btype = "paragraph"
        block = {"id": b.get("id") or f"b-{uuid.uuid4().hex[:8]}",
                 "type": btype, "text": text}
        if btype == "heading":
            try:
                block["level"] = max(1, min(3, int(b.get("level") or 2)))
            except (TypeError, ValueError):
                block["level"] = 2
        out.append(block)
    return out


def _normalise_ops(raw) -> list[dict]:
    """Validate the document-operation list a model may stage."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for o in raw:
        if not isinstance(o, dict):
            continue
        t = str(o.get("type") or "").strip().lower()
        if t not in _OP_TYPES:
            continue
        if t == "set_title" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip()})
        elif t == "set_style" and str(o.get("style") or "").lower() in ("mla", "apa", "chicago", "harvard"):
            out.append({"type": t, "style": str(o["style"]).lower()})
        elif t == "rename_section" and o.get("from") and o.get("to"):
            out.append({"type": t, "from": str(o["from"]).strip(), "to": str(o["to"]).strip()})
        elif t == "add_section" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip(),
                        "after": str(o.get("after") or "").strip()})
        elif t == "remove_section" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip()})
        elif t == "reorder" and isinstance(o.get("order"), list):
            order = [str(x).strip() for x in o["order"] if str(x).strip()]
            if order:
                out.append({"type": t, "order": order})
    return out


def _coursework_sources(citations: list[dict]) -> list[dict]:
    """Group retrieved chunks into citable course-material sources, each with a
    STABLE id (so re-citing across turns dedupes) and a pooled excerpt."""
    by_title: dict[str, dict] = {}
    for c in citations or []:
        title = (c.get("material_title") or "course material").strip()
        sid = "cw-" + hashlib.md5(title.lower().encode()).hexdigest()[:8]
        rec = by_title.setdefault(sid, {
            "id": sid, "type": "course_material", "title": title,
            "authors": [], "container": "", "year": "", "_excerpts": []})
        prev = (c.get("preview") or c.get("text") or "").strip()
        if prev:
            rec["_excerpts"].append(prev)
    out = []
    for rec in by_title.values():
        rec["excerpt"] = " […] ".join(rec.pop("_excerpts")[:3])[:700]
        out.append(rec)
    return out
