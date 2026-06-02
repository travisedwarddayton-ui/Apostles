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

from app.qwen import QwenError, chat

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
_HEAD_CAPS = re.compile(r"^[A-Z0-9][A-Z0-9 \-:&'(),./]+$")
_HEAD_WORD = re.compile(r"^(week|unit|module|session|lesson|part|chapter)\s+\d", re.I)
_LIST_LINE = re.compile(r"^([-•*•]|\d+[.)])\s+")


def deterministic_html(text: str) -> str:
    # collapse per-token newlines (pdf extractors emit one word per line); keep
    # paragraph breaks after sentence punctuation.
    t = re.sub(r"(\S)\n+(\S)",
               lambda m: (m.group(1) + "\n\n" + m.group(2))
               if m.group(1)[-1] in ".!?:;" else m.group(1) + " " + m.group(2),
               text or "")
    t = re.sub(r"\n{3,}", "\n\n", t)
    t = "\n".join(l.strip() for l in t.split("\n"))
    out: list[str] = []
    for b in [b.strip() for b in re.split(r"\n{2,}", t) if b.strip()]:
        one = "\n" not in b
        if one and len(b) < 90 and _HEAD_CAPS.match(b):
            out.append(f"<h2>{_H.escape(b)}</h2>")
        elif one and len(b) < 90 and _HEAD_WORD.match(b):
            out.append(f"<h3>{_H.escape(b)}</h3>")
        else:
            lines = b.split("\n")
            if len(lines) > 1 and all(_LIST_LINE.match(l) for l in lines):
                items = "".join(f"<li>{_H.escape(_LIST_LINE.sub('', l))}</li>" for l in lines)
                out.append(f"<ul>{items}</ul>")
            else:
                out.append(f"<p>{_H.escape(' '.join(lines))}</p>")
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


async def reformat_to_html(text: str) -> str:
    """Faithful readable HTML from raw chunk text. Falls back to the deterministic
    formatter if the model errors or drops content."""
    text = (text or "").strip()
    if not text:
        return ""
    try:
        out = await chat(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": text[:9000]}],
            max_tokens=4000, temperature=0.2)
    except QwenError as e:
        logger.warning("readable reformat failed, using deterministic: %s", e)
        return deterministic_html(text)
    html = sanitize_html(out)
    if not html:
        return deterministic_html(text)
    # content-preservation guard: the formatted text must keep (almost) all of the
    # source's significant tokens, and not collapse in length (= a summary).
    plain = re.sub(r"<[^>]+>", " ", html)
    src, got = _sig_tokens(text), _sig_tokens(plain)
    if not src:
        return deterministic_html(text)
    # Guard against SUMMARIZATION, not legitimate normalization (the model fixes
    # typos/abbreviations and restructures schedules into tables, which drops some
    # filler tokens and is desirable). A real summary loses many tokens AND gets
    # much shorter; a faithful reformat keeps ~most tokens and stays ≥ source length.
    keep = len(src & got) / len(src)
    if keep < 0.78 or len(plain) < 0.7 * len(text):
        logger.info("readable guard tripped (keep=%.2f len=%d/%d) → deterministic",
                    keep, len(plain), len(text))
        return deterministic_html(text)
    return html
