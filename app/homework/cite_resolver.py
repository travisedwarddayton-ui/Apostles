"""Verify model-proposed citations against REAL bibliographic sources.

The autonomous draft / chat agents can emit a plausible-looking but INVENTED
source (e.g. "Dramatic Circumstances" by "Anonymous", example.com). A prompt
that says "never invent a source" does not stop hallucination — so every
model-proposed source is deep-searched here and kept ONLY when a real record
is found whose title closely matches; otherwise it is dropped and its in-text
[[cite:ref]] token stripped.  The bibliography therefore never carries a
fabricated entry.

Deep search order: CrossRef (DOI lookup, then bibliographic query) → keyless
web (DuckDuckGo, reusing cite_finder).  A coursework citation (cw-* id) is the
student's own material and is never routed here.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import httpx

from app.homework.citation_engine import normalize_source
from app.homework.cite_finder import find_web

logger = logging.getLogger(__name__)

_CR_BASE = "https://api.crossref.org/works"
_UA = {"User-Agent": "dio-homework/1.0 (mailto:noreply@realtimedata.io)"}

_FAKE_DOMAINS = ("example.com", "example.org", "example.net", "example.edu")
_FAKE_NAMES = {"", "anonymous", "anon", "anon.", "unknown", "n/a", "na", "n.a.",
               "the author", "author", "various", "various authors", "staff",
               "editor", "editors", "no author"}
_CITE_TOKEN = re.compile(r"\s?\[\[cite:([^\]\|]+?)(?:\|[^\]]*)?\]\]")


def _families(s: dict) -> list[str]:
    return [(a.get("family") or "").strip().lower()
            for a in (s.get("authors") or []) if (a.get("family") or "").strip()]


def _is_placeholder(s: dict) -> bool:
    """A hallucination marker — the model had no real source. Drop, don't try to
    substitute a title-collision work."""
    dom = urlparse((s.get("url") or "").lower()).netloc.replace("www.", "")
    if any(f in dom for f in _FAKE_DOMAINS):
        return True
    fams = _families(s)
    if fams and all(f in _FAKE_NAMES for f in fams):
        return True
    pub = (s.get("publisher") or "").strip().lower()
    if not fams and pub in _FAKE_NAMES and not (s.get("container") or "").strip():
        return True
    return False


def _author_ok(proposed: dict, cand: dict) -> bool:
    """Require at least one proposed author to appear in the real candidate, so
    we never swap in an unrelated work that merely shares title words. When the
    model named no author (e.g. an org/web source) fall back to title-only."""
    pf = set(_families(proposed))
    if not pf:
        return True
    cf = {(a.get("family") or "").strip().lower() for a in (cand.get("authors") or [])}
    return bool(pf & cf)


def _map_cr_type(t: str | None) -> str:
    t = (t or "").lower()
    if "journal" in t or "article" in t or "proceedings" in t:
        return "article"
    if "chapter" in t:
        return "chapter"
    if "book" in t or "monograph" in t:
        return "book"
    return "other"


def _title_tokens(t: str) -> set[str]:
    return set(re.sub(r"[^a-z0-9 ]", " ", (t or "").lower()).split())


def _title_match(proposed: str, real: str) -> bool:
    """Strong overlap so we never swap in an unrelated real work — and a
    fabricated title (no real counterpart) fails to match and gets dropped."""
    a, b = _title_tokens(proposed), _title_tokens(real)
    a.discard("the"); a.discard("a"); a.discard("an"); a.discard("of")
    b.discard("the"); b.discard("a"); b.discard("an"); b.discard("of")
    if len(a) < 1 or len(b) < 1:
        return False
    inter = len(a & b)
    return inter / max(1, min(len(a), len(b))) >= 0.6


def _to_source(it: dict) -> dict | None:
    title = (it.get("title") or [""])
    title = title[0] if isinstance(title, list) else title
    if not (title or "").strip():
        return None
    authors = [{"family": a.get("family", ""), "given": a.get("given", "")}
               for a in it.get("author", []) if isinstance(a, dict) and a.get("family")]
    year = ""
    try:
        year = str((it.get("issued", {}).get("date-parts", [[None]]) or [[None]])[0][0] or "")
    except Exception:
        year = ""
    cont = it.get("container-title") or [""]
    return normalize_source({
        "type": _map_cr_type(it.get("type")),
        "authors": authors, "title": title,
        "container": cont[0] if isinstance(cont, list) else (cont or ""),
        "publisher": it.get("publisher", "") or "",
        "year": year, "url": it.get("URL", "") or "",
        "doi": it.get("DOI", "") or "",
    })


async def _crossref_doi(client: httpx.AsyncClient, doi: str) -> dict | None:
    try:
        r = await client.get(f"{_CR_BASE}/{doi.strip()}")
        if r.status_code != 200:
            return None
        return _to_source(r.json().get("message", {}))
    except Exception:
        return None


async def _crossref_query(client: httpx.AsyncClient, query: str, rows: int = 4) -> list[dict]:
    try:
        r = await client.get(_CR_BASE, params={
            "query.bibliographic": query[:300], "rows": rows,
            "select": "title,author,issued,container-title,publisher,DOI,URL,type"})
        if r.status_code != 200:
            return []
        items = (r.json().get("message", {}) or {}).get("items", []) or []
    except Exception as e:
        logger.debug("crossref query failed: %s", e)
        return []
    return [s for s in (_to_source(it) for it in items) if s]


async def _openlibrary_query(client: httpx.AsyncClient, title: str, author: str) -> list[dict]:
    """Real books/plays (CrossRef is weak on primary literary texts)."""
    try:
        params = {"title": title[:200], "limit": 5,
                  "fields": "title,author_name,first_publish_year,publisher,key"}
        if author:
            params["author"] = author[:80]
        r = await client.get("https://openlibrary.org/search.json", params=params)
        if r.status_code != 200:
            return []
        docs = (r.json() or {}).get("docs", []) or []
    except Exception as e:
        logger.debug("openlibrary query failed: %s", e)
        return []
    out = []
    for d in docs:
        t = d.get("title") or ""
        if not t:
            continue
        authors = []
        for n in (d.get("author_name") or []):
            parts = n.split()
            authors.append({"family": parts[-1] if parts else n,
                            "given": " ".join(parts[:-1])})
        pubs = d.get("publisher") or []
        out.append(normalize_source({
            "type": "book", "title": t, "authors": authors,
            "publisher": pubs[0] if isinstance(pubs, list) and pubs else "",
            "year": str(d.get("first_publish_year") or ""),
            "url": ("https://openlibrary.org" + d["key"]) if d.get("key") else ""}))
    return out


def _proposed_title(s: dict) -> str:
    return (s.get("title") or "").strip()


def _authors_str(s: dict) -> str:
    return " ".join(a.get("family", "") for a in (s.get("authors") or []) if a.get("family"))


async def _resolve_one(client: httpx.AsyncClient, s: dict) -> dict | None:
    """Return a REAL source matching the model's proposed one, or None.

    A placeholder/fabrication is dropped outright (we have no evidence of a real
    source, so we never substitute a title-collision work). Otherwise we accept
    a real record only on a strong title match AND author corroboration."""
    if _is_placeholder(s):
        return None
    title = _proposed_title(s)
    if not title:
        return None

    # 1) If the model supplied a DOI, verify it directly (strongest signal).
    doi = (s.get("doi") or "").strip()
    if doi:
        real = await _crossref_doi(client, doi)
        if real and _title_match(title, real.get("title", "")) and _author_ok(s, real):
            return {**real, "doi": doi}

    # 2) Bibliographic search — strong title match AND a matching author.
    q = (title + " " + _authors_str(s)).strip()
    for cand in await _crossref_query(client, q):
        if _title_match(title, cand.get("title", "")) and _author_ok(s, cand):
            return cand

    # 2b) OpenLibrary — real books/plays/primary literary texts.
    for cand in await _openlibrary_query(client, title, _authors_str(s)):
        if _title_match(title, cand.get("title", "")) and _author_ok(s, cand):
            return cand

    # 3) Keyless web fallback — real titles + URLs only, never a placeholder
    #    domain, and only for a multi-word title (single words collide too
    #    easily). Web rows carry no authors, so this rests on the title match.
    if len(_title_tokens(title)) >= 2:
        try:
            for w in await find_web(text=q, max_results=5):
                src = w.get("source") or {}
                dom = urlparse((src.get("url") or "").lower()).netloc.replace("www.", "")
                if any(f in dom for f in _FAKE_DOMAINS):
                    continue
                if _title_match(title, src.get("title", "")):
                    return normalize_source(src)
        except Exception as e:
            logger.debug("web resolve failed: %s", e)
    return None


def strip_refs(blocks: list[dict], dropped: set[str]) -> list[dict]:
    """Remove [[cite:ref]] tokens whose ref was dropped (no real source found)."""
    if not dropped:
        return blocks
    out = []
    for b in blocks:
        t = b.get("text")
        if isinstance(t, str) and "[[cite:" in t:
            t = _CITE_TOKEN.sub(
                lambda m: "" if m.group(1).strip() in dropped else m.group(0), t)
            b = {**b, "text": t}
        out.append(b)
    return out


async def verify_sources(sources: list[dict]) -> tuple[list[dict], set[str]]:
    """Deep-search each model-proposed source. Returns (verified_sources,
    dropped_refs) — verified sources keep their original `ref` (so the in-text
    token still resolves) but carry REAL metadata; everything unverifiable is
    reported in dropped_refs for token stripping.  Coursework (cw-*) ids are
    assumed real and skipped."""
    sources = [s for s in (sources or []) if isinstance(s, dict)]
    if not sources:
        return [], set()
    verified: list[dict] = []
    dropped: set[str] = set()
    async with httpx.AsyncClient(timeout=12, follow_redirects=True, headers=_UA) as client:
        results = await asyncio.gather(
            *(_resolve_one(client, s) for s in sources), return_exceptions=True)
    for s, real in zip(sources, results):
        ref = (s.get("ref") or s.get("id") or "").strip()
        if isinstance(real, dict) and real.get("title"):
            verified.append({**real, "ref": ref} if ref else real)
        else:
            if ref:
                dropped.add(ref)
            logger.info("dropped unverifiable citation: %r", _proposed_title(s))
    return verified, dropped
