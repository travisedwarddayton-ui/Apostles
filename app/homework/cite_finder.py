"""Find a citation for a passage — real, verifiable sources only.

Two providers, run concurrently, returned as ranked candidates:

  • coursework — embed the passage (Voyage) and match it against the
    student's ingested course materials. Grounded + preferred (tier 1).
  • academic  — a keyless Crossref search for the real, published,
    DOI-backed work that supports the passage (tier 2). Crossref is an
    index of ~150M scholarly records across every discipline, so every
    candidate is a genuine work with real authors/year/DOI — the model
    never *names* a source from memory (that was the old fabrication
    vector, now removed).

Each candidate carries a normalized source record ready to hand to the
existing /sources endpoint; the caller (or the whole-document autocite
graph) adds the chosen one and inserts the in-text token. The model's
only job is to PICK the candidate that genuinely supports the passage —
or pick nothing. It never invents titles, authors, or URLs.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re

import httpx

from app.homework.citation_engine import normalize_source
from app.homework.doc_graph import _coursework_sources
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Citation priority tiers (lower = preferred for the bibliography):
#   1 = direct learning resource (the student's coursework)
#   2 = scholarly source (a real, DOI-backed work from Crossref)
_TIER_LABEL = {1: "learning resource", 2: "scholarly"}


# ─────────────────────────────────────────────────────────────────────────
# coursework (tier 1 — the student's own ingested materials)
# ─────────────────────────────────────────────────────────────────────────

async def find_coursework(*, email: str, text: str, course_lms_id: str | None,
                          assignment_lms_id: str | None,
                          min_score: float = 0.42) -> dict | None:
    try:
        _ctx, cites = await ground(
            email=email, query=text, assignment_lms_id=assignment_lms_id,
            course_lms_id=course_lms_id, top_k=1)
    except Exception as e:
        logger.debug("cite coursework failed: %s", e)
        return None
    if not cites or cites[0].get("score", 0) < min_score:
        return None
    top = cites[0]
    cw = _coursework_sources([top])
    if not cw:
        return None
    src = {k: v for k, v in cw[0].items() if k != "excerpt"}
    return {
        "provider": "coursework",
        "tier": 1, "tier_label": _TIER_LABEL[1],
        "score": round(float(top["score"]), 3),
        "snippet": (top.get("preview") or "")[:180],
        "source": normalize_source(src) | {"id": src.get("id")},
        "label": src.get("title") or "course material",
    }


# ─────────────────────────────────────────────────────────────────────────
# academic (tier 2 — Crossref: real, DOI-backed scholarly works, keyless)
# ─────────────────────────────────────────────────────────────────────────

_CROSSREF_URL = "https://api.crossref.org/works"
# Crossref's "polite pool" wants a contact in the UA; it gets us better
# rate limits and is the documented way to identify a keyless client.
_CROSSREF_UA = "dio-student/1.0 (mailto:travis@realtimedata.ai)"


def _crossref_id(doi: str, title: str) -> str:
    """Deterministic source id so re-running autocite dedupes instead of
    piling up duplicate bibliography entries."""
    seed = (doi or title or "").strip().lower()
    return "xr-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]


def _crossref_type(raw_type: str) -> str:
    t = (raw_type or "").lower()
    if "book" in t and "chapter" in t:
        return "chapter"
    if "book" in t:
        return "book"
    # journal-article, proceedings-article, posted-content, report, ...
    return "article"


def _crossref_source(item: dict) -> dict | None:
    title = (item.get("title") or [""])
    title = (title[0] if title else "").strip()
    if not title:
        return None
    authors: list[dict] = []
    for a in (item.get("author") or [])[:12]:
        fam = (a.get("family") or "").strip()
        giv = (a.get("given") or "").strip()
        if fam or giv:
            authors.append({"family": fam, "given": giv})
    year = ""
    dp = (item.get("issued") or {}).get("date-parts") or [[None]]
    if dp and dp[0] and dp[0][0]:
        year = str(dp[0][0])
    container = item.get("container-title") or []
    container = (container[0] if container else "").strip()
    doi = (item.get("DOI") or "").strip()
    url = f"https://doi.org/{doi}" if doi else (item.get("URL") or "").strip()
    src = normalize_source({
        "type": _crossref_type(item.get("type")),
        "authors": authors,
        "title": title,
        "container": container,
        "publisher": (item.get("publisher") or "").strip(),
        "url": url,
        "year": year,
    })
    src["doi"] = doi
    src["id"] = _crossref_id(doi, title)
    return src


async def find_academic(*, text: str, max_results: int = 3) -> list[dict]:
    """Query Crossref for real scholarly works that match the passage.

    Uses `query.bibliographic` (title/author/container-weighted relevance),
    which is the right field for "find the work this claim draws on". Returns
    real, DOI-backed candidates only — no invented sources, no scraped HTML.
    """
    query = re.sub(r"\s+", " ", text).strip()[:300]
    if len(query) < 12:
        return []
    params = {
        "query.bibliographic": query,
        "rows": str(max(1, max_results)),
        "select": "title,author,container-title,issued,DOI,URL,type,publisher",
    }
    try:
        async with httpx.AsyncClient(
                timeout=15, headers={"User-Agent": _CROSSREF_UA}) as c:
            r = await c.get(_CROSSREF_URL, params=params)
            r.raise_for_status()
            items = (r.json().get("message") or {}).get("items") or []
    except Exception as e:
        logger.debug("crossref search failed: %s", e)
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for it in items[:max_results]:
        src = _crossref_source(it)
        if not src or src["id"] in seen:
            continue
        seen.add(src["id"])
        out.append({
            "provider": "academic",
            "tier": 2, "tier_label": _TIER_LABEL[2],
            "score": 0.5,
            "snippet": (src.get("container") or ""),
            "source": src,
            "label": src.get("title"),
        })
    return out


# Back-compat alias: the old keyless-web provider is gone (DuckDuckGo scrape),
# replaced by the real academic index. `cite_resolver` still imports `find_web`
# as a title-verification fallback — delegate it to Crossref so that path also
# yields real, DOI-backed sources instead of scraped HTML.
async def find_web(*, text: str, max_results: int = 3) -> list[dict]:
    return await find_academic(text=text, max_results=max_results)


# ─────────────────────────────────────────────────────────────────────────
# orchestrate
# ─────────────────────────────────────────────────────────────────────────

async def find_citations(*, email: str, text: str, course_lms_id: str | None,
                         assignment_lms_id: str | None) -> list[dict]:
    """Run the providers concurrently; return ranked REAL candidates
    (coursework first, then Crossref scholarly)."""
    cw, academic = await asyncio.gather(
        find_coursework(email=email, text=text, course_lms_id=course_lms_id,
                        assignment_lms_id=assignment_lms_id),
        find_academic(text=text),
        return_exceptions=True,
    )
    candidates: list[dict] = []
    if isinstance(cw, dict):
        candidates.append(cw)
    if isinstance(academic, list):
        candidates.extend(academic)
    # Priority order: learning resource (1) → scholarly (2).
    candidates.sort(key=lambda c: (c.get("tier", 3), -c.get("score", 0)))
    return candidates[:6]


async def predict_citation(*, email: str, text: str, course_lms_id: str | None,
                           assignment_lms_id: str | None) -> dict:
    """Passage → the model PICKS the single best real citation and returns it
    ready to insert.  Gathers candidates (coursework/Crossref), then asks the
    model to pick the one that genuinely supports the passage (or -1 if none
    is credible — never forces a citation).  Returns {chosen, candidates}."""
    candidates = await find_citations(
        email=email, text=text, course_lms_id=course_lms_id,
        assignment_lms_id=assignment_lms_id)
    if not candidates:
        return {"chosen": None, "candidates": []}

    lines = []
    for i, c in enumerate(candidates):
        s = c["source"]
        auth = ", ".join(a.get("family", "") for a in s.get("authors", []) if a.get("family"))
        bits = [f'{i}: [tier {c.get("tier", 3)} · {c.get("tier_label", "web")}] "{c["label"]}"']
        if auth:
            bits.append(f"by {auth}")
        if s.get("year"):
            bits.append(f'({s["year"]})')
        if c.get("snippet"):
            bits.append(f'— {c["snippet"][:120]}')
        lines.append(" ".join(bits))

    system = (
        "/no_think\n"
        "You pick the single best source to cite for a passage of a student's "
        "paper. Pick the HIGHEST-PRIORITY candidate that GENUINELY supports the "
        "passage — the source must actually be about the claim, not merely share "
        "a keyword. Priority:\n"
        "  tier 1 — a direct learning resource (the student's own course "
        "material): use it whenever it genuinely fits;\n"
        "  tier 2 — a scholarly source (real journal article / book): use only "
        "if no tier-1 source fits.\n"
        "Never jump to a lower-priority tier when a higher one genuinely "
        "supports the passage. If NONE genuinely supports it, choose -1 (do not "
        "force a citation). Output ONLY JSON: "
        '{"choice": int, "locator": "page/section if known else empty", '
        '"why": "short reason"}.'
    )
    user = (f"Passage:\n{text[:800]}\n\nCandidate sources:\n"
            + "\n".join(lines) + "\n\nReturn ONLY the JSON object.")
    choice, locator, why = 0, "", ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=200, temperature=0.1)
        if isinstance(b, dict):
            ci = b.get("choice")
            if isinstance(ci, int) and (ci == -1 or 0 <= ci < len(candidates)):
                choice = ci
            locator = str(b.get("locator") or "").strip()
            why = str(b.get("why") or "").strip()
    except QwenError as e:
        logger.debug("predict_citation pick failed: %s", e)

    chosen = None if choice == -1 else {
        **candidates[choice], "locator": locator, "why": why}
    return {"chosen": chosen, "candidates": candidates}
