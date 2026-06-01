"""Find a citation for a passage the student selected ("cite this").

Three providers, run concurrently, returned as ranked candidates:

  • coursework — embed the passage (Voyage) and match it against the
    student's ingested course materials. Grounded + preferred.
  • knowledge — ask the local model to name the specific REAL published
    work the passage draws on (canonical texts). Never fabricated.
  • web — a keyless DuckDuckGo search for a supporting source (real
    titles + URLs, so no invented links).

Each candidate carries a normalized source record ready to hand to the
existing /sources endpoint; the caller adds the chosen one and inserts
the in-text token.
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx

from app.homework.citation_engine import normalize_source
from app.homework.blocks import _coursework_sources
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Citation priority tiers (lower = preferred for the bibliography):
#   1 = direct learning resource (the student's coursework)
#   2 = scholarly source (book / journal / academic site)
#   3 = general open web (study guides, blogs, etc.)
_TIER_LABEL = {1: "learning resource", 2: "scholarly", 3: "web"}

_SCHOLARLY_DOMAINS = {
    "jstor.org", "doi.org", "ncbi.nlm.nih.gov", "pubmed.ncbi.nlm.nih.gov",
    "sciencedirect.com", "springer.com", "link.springer.com",
    "onlinelibrary.wiley.com", "tandfonline.com", "cambridge.org",
    "academic.oup.com", "oup.com", "sagepub.com", "researchgate.net",
    "semanticscholar.org", "arxiv.org", "scholar.google.com",
    "muse.jhu.edu", "proquest.com", "nature.com", "plos.org", "jstor",
}


def _web_tier(url: str) -> int:
    """Scholarly web (journals, .edu, .gov) = tier 2; everything else = 3."""
    dom = urlparse(url).netloc.replace("www.", "").lower()
    if dom in _SCHOLARLY_DOMAINS or dom.endswith((".edu", ".gov", ".ac.uk")):
        return 2
    if any(s in dom for s in ("jstor", "springer", "wiley", "tandfonline", "oup")):
        return 2
    return 3


# ─────────────────────────────────────────────────────────────────────────
# coursework
# ─────────────────────────────────────────────────────────────────────────

async def find_coursework(*, email: str, text: str, course_lms_id: str | None,
                          assignment_lms_id: str | None,
                          min_score: float = 0.25) -> dict | None:
    # NOTE: this is a coarse NOISE floor, not a precision gate. Voyage-2048d
    # cosine puts genuinely-relevant course materials around 0.28-0.35 (the old
    # 0.42 was stale Jina-era calibration and silently hid the student's own
    # coursework, forcing the agent onto web sources). Fine-grained relevance is
    # decided downstream by the LLM assessors (evidence `assess` / predict_citation
    # picker, which can reject with -1), so surfacing the top match is safe.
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
# the model's own knowledge of real works
# ─────────────────────────────────────────────────────────────────────────

async def find_known_work(*, text: str) -> dict | None:
    system = (
        "/no_think\n"
        "You identify the specific, REAL, published work a passage of a "
        "student's paper most directly draws on or refers to — a book, play, "
        "article, or named author's work you are confident genuinely exists. "
        "Only answer when you are sure the work is real and identifiable. "
        "Output ONLY JSON: {\"found\": bool, \"source\": {\"type\":"
        "\"book|article|chapter|web|other\",\"authors\":[{\"family\",\"given\"}],"
        "\"title\":string,\"container\":string,\"publisher\":string,"
        "\"year\":string}}. If nothing real clearly applies, {\"found\": false}."
    )
    user = f"Passage:\n{text[:1200]}\n\nReturn ONLY the JSON object."
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=350, temperature=0.1)
    except QwenError:
        return None
    if not (isinstance(b, dict) and b.get("found")):
        return None
    s = b.get("source")
    if not (isinstance(s, dict) and s.get("title")):
        return None
    return {
        "provider": "knowledge",
        "tier": 2, "tier_label": _TIER_LABEL[2],
        "score": 0.5,
        "snippet": "",
        "source": normalize_source(s),
        "label": s.get("title"),
    }


# ─────────────────────────────────────────────────────────────────────────
# open web (keyless DuckDuckGo HTML)
# ─────────────────────────────────────────────────────────────────────────

# Each DDG HTML result is a block carrying a title link and a snippet link; we
# parse per-block so the snippet (the real content we ground on + cite) stays
# paired with its title/url.
_DDG_RESULT = re.compile(r'<div class="result__body">(.*?)</div>\s*</div>', re.DOTALL)
_DDG_A = re.compile(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_DDG_SNIPPET = re.compile(r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>', re.DOTALL)


def _ddg_unwrap(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    if "duckduckgo.com/l/" in href and "uddg=" in href:
        q = parse_qs(urlparse(href).query)
        if q.get("uddg"):
            return q["uddg"][0]
    return href


def _strip(html_text: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", html_text)).strip()


async def web_search(query: str, *, max_results: int = 5) -> list[dict]:
    """Keyless DuckDuckGo HTML search returning real results WITH snippets —
    the factual content the agent grounds a thesis/claim on and cites. Never
    fabricates titles or URLs."""
    query = re.sub(r"\s+", " ", query).strip()[:200]
    if not query:
        return []
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}) as c:
            r = await c.post("https://html.duckduckgo.com/html/", data={"q": query})
            r.raise_for_status()
        blocks = _DDG_RESULT.findall(r.text) or [r.text]
    except Exception as e:
        logger.debug("web search failed: %s", e)
        return []
    out: list[dict] = []
    for blk in blocks:
        a = _DDG_A.search(blk)
        if not a:
            continue
        url = _ddg_unwrap(a.group(1))
        title = _strip(a.group(2))
        if not title or not url.startswith("http"):
            continue
        sn = _DDG_SNIPPET.search(blk)
        snippet = _strip(sn.group(1))[:320] if sn else ""
        out.append({
            "title": title, "url": url,
            "domain": urlparse(url).netloc.replace("www.", ""),
            "snippet": snippet, "tier": _web_tier(url),
        })
        if len(out) >= max_results:
            break
    return out


async def find_web(*, text: str, max_results: int = 3) -> list[dict]:
    hits = await web_search(text, max_results=max_results)
    out: list[dict] = []
    for h in hits:
        out.append({
            "provider": "web",
            "tier": h["tier"], "tier_label": _TIER_LABEL[h["tier"]],
            "score": 0.3,
            "snippet": h.get("snippet", ""),
            "source": normalize_source({
                "type": "web", "authors": [], "title": h["title"],
                "container": h["domain"], "url": h["url"], "year": "",
            }),
            "label": h["title"],
        })
    return out


# ─────────────────────────────────────────────────────────────────────────
# orchestrate
# ─────────────────────────────────────────────────────────────────────────

async def find_citations(*, email: str, text: str, course_lms_id: str | None,
                         assignment_lms_id: str | None) -> list[dict]:
    """Run all providers concurrently; return ranked candidates
    (coursework first, then known work, then web)."""
    cw, known, web = await asyncio.gather(
        find_coursework(email=email, text=text, course_lms_id=course_lms_id,
                        assignment_lms_id=assignment_lms_id),
        find_known_work(text=text),
        find_web(text=text),
        return_exceptions=True,
    )
    candidates: list[dict] = []
    if isinstance(cw, dict):
        candidates.append(cw)
    if isinstance(known, dict):
        candidates.append(known)
    if isinstance(web, list):
        candidates.extend(web)
    # Priority order: learning resource (1) → scholarly (2) → web (3).
    candidates.sort(key=lambda c: (c.get("tier", 3), -c.get("score", 0)))
    return candidates[:6]


async def predict_citation(*, email: str, text: str, course_lms_id: str | None,
                           assignment_lms_id: str | None) -> dict:
    """Highlight → the model PREDICTS the single best citation and returns it
    ready to insert.  Gathers candidates (coursework/known/web), then asks the
    model to pick the one that genuinely supports the passage (or -1 if none
    is credible).  Returns {chosen, candidates}."""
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
        if c.get("snippet"):
            bits.append(f'— excerpt: {c["snippet"][:160]}')
        lines.append(" ".join(bits))

    system = (
        "/no_think\n"
        "You pick the single best source to cite for a highlighted passage of "
        "a student's paper. Pick the HIGHEST-PRIORITY candidate that genuinely "
        "supports the passage, by this strict priority:\n"
        "  tier 1 — a direct learning resource (the student's own course "
        "material): use it whenever it genuinely fits;\n"
        "  tier 2 — a scholarly source (book, journal article, academic site): "
        "use only if no tier-1 source fits;\n"
        "  tier 3 — a general web page: use only as a last resort.\n"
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
