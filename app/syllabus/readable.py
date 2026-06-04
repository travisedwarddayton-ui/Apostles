"""Readable syllabus representation built from the ingested CHUNKS.

A student should be able to read a syllabus inside Dio without depending on the
live LMS PDF (which needs a fresh session). We already store the extracted text;
this turns it into a clean, FAITHFUL HTML document — headings, paragraphs, lists,
and tables for schedules — preserving every fact (dates, assignments, policies).

Generated once per (resource, content-hash) and cached in Mongo; the client also
caches it in localStorage so reopening is instant and offline-friendly.

Faithfulness first: the LLM only RE-FORMATS; a content-preservation guard checks
that the structured output kept the source's significant tokens, and falls back
to a deterministic formatter (faithful by construction) if it didn't.
"""

from __future__ import annotations

import hashlib
import html as _H
import logging
import re

from app.qwen import QwenError, chat, chat_json

logger = logging.getLogger(__name__)


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


# ── sanitiser: allow only safe structural tags, strip ALL attributes ──────────
_ALLOWED = {"h1", "h2", "h3", "h4", "p", "ul", "ol", "li", "table", "thead",
            "tbody", "tr", "th", "td", "strong", "em", "b", "i", "br", "hr",
            "blockquote"}
_TAG_RE = re.compile(r"<\s*(/?)\s*([a-zA-Z0-9]+)[^>]*>")


def sanitize_html(s: str) -> str:
    s = (s or "").replace("```html", "").replace("```", "")

    def repl(m):
        closing, tag = m.group(1), m.group(2).lower()
        if tag not in _ALLOWED:
            return ""
        return f"</{tag}>" if closing else f"<{tag}>"

    return _TAG_RE.sub(repl, s).strip()


# ── deterministic faithful formatter (fallback + faithful base) ───────────────
# PDF extractors emit one word per line and separate words with mixed whitespace
# ("Intro\n \nto\n \nSong"), so structure can't be trusted. The faithful fallback
# FLATTENS all whitespace into single spaces (guaranteeing we never render one
# word per line) and re-paragraphs on sentence boundaries — readable, same words.
def deterministic_html(text: str) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    if not flat:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(])", flat)
    out, buf = [], []
    for s in sentences:
        if not s.strip():
            continue
        buf.append(s.strip())
        if len(buf) >= 3:
            out.append("<p>" + _H.escape(" ".join(buf)) + "</p>")
            buf = []
    if buf:
        out.append("<p>" + _H.escape(" ".join(buf)) + "</p>")
    return "".join(out)


_SYSTEM = (
    "/no_think\n"
    "You re-format the RAW extracted text of a course syllabus into clean, "
    "readable HTML so a student can read it comfortably. This is a FORMATTING task "
    "ONLY.\n"
    "RULES (critical):\n"
    "• Preserve EVERY fact verbatim — every date, deadline, assignment, percentage, "
    "policy, room, name, and number. Do NOT summarize, paraphrase, omit, reorder "
    "facts, or invent anything.\n"
    "• Only ADD structure: <h2>/<h3> for section titles, <p> for prose, <ul>/<li> "
    "for lists, and a <table> for a weekly schedule / grade breakdown when the text "
    "is clearly tabular. Fix obvious extractor artifacts (words split across lines, "
    "stray single-character lines).\n"
    "• Output ONLY the HTML fragment (no <html>/<body>, no markdown fences, no "
    "commentary). Allowed tags: h2,h3,h4,p,ul,ol,li,table,thead,tbody,tr,th,td,"
    "strong,em,br,hr,blockquote."
)


def _sig_tokens(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{4,}", (s or "").lower()))


# Reformat in windows so the WHOLE syllabus is structured (not truncated). A 27B
# model handles ~7k chars/call comfortably; long syllabi span a few windows.
_WINDOW = 7000
_MAX_CHUNKS = 8


def _split_windows(text: str, window: int) -> list[str]:
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if cur and len(cur) + len(ln) + 1 > window:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


async def _reformat_one(text: str) -> str:
    """Reformat ONE window of raw text → faithful HTML, guarded, with fallback."""
    try:
        out = await chat(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": text}],
            max_tokens=5000, temperature=0.2)
    except QwenError as e:
        logger.warning("readable reformat failed, using deterministic: %s", e)
        return deterministic_html(text)
    html = sanitize_html(out)
    if not html:
        return deterministic_html(text)
    # Guard against SUMMARIZATION, not legitimate normalization (joining token-split
    # words, fixing typos, building tables is desirable). Compare to the FLATTENED
    # source length so the extractor's whitespace doesn't skew the ratio.
    plain = re.sub(r"<[^>]+>", " ", html)
    src, got = _sig_tokens(text), _sig_tokens(plain)
    if not src:
        return deterministic_html(text)
    flat_src = re.sub(r"\s+", " ", text).strip()
    flat_out = re.sub(r"\s+", " ", plain).strip()
    keep = len(src & got) / len(src)
    if keep < 0.78 or len(flat_out) < 0.6 * len(flat_src):
        logger.info("readable guard tripped (keep=%.2f) → deterministic", keep)
        return deterministic_html(text)
    return html


_Q_SYSTEM = (
    "/no_think\n"
    "From this course syllabus, write 4 SHORT, SPECIFIC questions a student would "
    "actually ask about it — about deadlines, grading weights, attendance/late "
    "policies, the schedule, required materials, office hours, or exams — things "
    "THIS syllabus answers. Each ≤ 12 words, concrete (name the real thing, not "
    "'what are the policies'). Output ONLY JSON: {\"questions\": [\"...\", ...]}."
)


async def suggest_questions(text: str) -> list[str]:
    """4 grounded starter questions about the syllabus the student can click."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        b = await chat_json(
            [{"role": "system", "content": _Q_SYSTEM},
             {"role": "user", "content": re.sub(r"\s+", " ", text)[:6000]}],
            max_tokens=300, temperature=0.4)
        if isinstance(b, dict):
            qs = [re.sub(r"\s+", " ", str(q)).strip() for q in (b.get("questions") or [])]
            return [q for q in qs if q][:5]
    except QwenError as e:
        logger.debug("suggest_questions failed: %s", e)
    return []


async def reformat_to_html(text: str) -> str:
    """Faithful readable HTML from raw chunk text — reformats the WHOLE syllabus,
    window by window for long ones (no truncation)."""
    text = (text or "").strip()
    if not text:
        return ""
    if len(text) <= _WINDOW:
        return await _reformat_one(text)
    chunks = _split_windows(text, _WINDOW)
    parts = [await _reformat_one(c) for c in chunks[:_MAX_CHUNKS]]
    if len(chunks) > _MAX_CHUNKS:   # rare overflow → faithful flattened tail
        parts.append(deterministic_html("\n".join(chunks[_MAX_CHUNKS:])))
    return "\n".join(p for p in parts if p)
