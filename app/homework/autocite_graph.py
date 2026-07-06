"""Whole-document citation pass — read the entire paper, find the claims that
need support, and attach REAL, verified citations to each.

This is the "make my paper highly relevant and cited" pass. Where cite_finder's
`predict_citation` handles a single highlighted passage, this LangGraph scans
the *whole* document, so a student can write freely and then cite everything at
once.

Pipeline (a real StateGraph):

    extract → research → apply

  • extract  — the model reads every body block and returns the CITABLE
    claims: factual assertions, statistics, specific attributions, definitions,
    historical facts. Each claim is anchored to an EXACT verbatim quote from a
    block (so we can place the token precisely) and NOT to the student's own
    thesis / opinions / transitions. Claims already followed by a citation are
    dropped (idempotency).

  • research — per claim, fan out over the real providers (coursework + Crossref)
    and let the model PICK the source that genuinely supports the claim, or pick
    nothing. Reuses cite_finder.predict_citation, so the same anti-fabrication
    gate applies: real candidates only, and −1 when none truly fits.

  • apply    — insert `[[cite:ID]]` right after each supported quote, add the
    real sources (deterministic ids → dedupe), and produce an honest report of
    what got cited and what could not be supported. Claims with no genuine
    source are NEVER given a fabricated one — they're reported as gaps.

The graph is pure: it returns new blocks/sources + a report and writes nothing.
The API endpoint owns persistence (versioning) — which also makes this testable
on a synthetic document without touching any real student data.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.cite_finder import predict_citation
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Bound how much we scan / how many external lookups we fan out, so a huge
# paper can't spawn hundreds of Crossref + model calls. Anything past the cap
# is logged, never silently dropped.
_MAX_BLOCK_CHARS = 16000
_MAX_CLAIMS = 16
_RESEARCH_CONCURRENCY = 4

_HEADING_TYPES = {"heading", "h1", "h2", "h3", "title", "subtitle"}
_CITE_AFTER = re.compile(r"^\s*\[\[cite:", re.IGNORECASE)


class AutociteState(TypedDict, total=False):
    email: str
    course_lms_id: str | None
    assignment_lms_id: str | None
    blocks: list[dict]                # working copy (mutated by apply)
    sources: list[dict]               # working copy (mutated by apply)
    claims: list[dict]                # [{block_id, quote, why}]
    decisions: list[dict]             # [{claim, chosen|None}]
    report: dict                      # {cited: [...], unsupported: [...], scanned}


def _body_blocks(blocks: list[dict]) -> list[dict]:
    """Body text worth scanning — skip headings/titles and trivially short bits."""
    out = []
    for b in blocks:
        if (b.get("type") or "paragraph").lower() in _HEADING_TYPES:
            continue
        t = (b.get("text") or "").strip()
        if len(t) >= 60 and b.get("id"):
            out.append(b)
    return out


def _already_cited(text: str, quote: str) -> bool:
    """True if the text right after `quote` already carries a citation token."""
    pos = text.find(quote)
    if pos == -1:
        return False
    return bool(_CITE_AFTER.match(text[pos + len(quote):]))


async def extract_claims_node(state: AutociteState) -> dict:
    body = _body_blocks(state.get("blocks") or [])
    if not body:
        return {"claims": []}

    # Assemble the whole-document view, capped. Log if we truncate.
    lines, total = [], 0
    for b in body:
        seg = f'[{b["id"]}] {(b.get("text") or "").strip()}'
        if total + len(seg) > _MAX_BLOCK_CHARS:
            logger.info("autocite: truncating scan at %d chars (%d/%d blocks)",
                        total, body.index(b), len(body))
            break
        lines.append(seg)
        total += len(seg)
    doc_view = "\n\n".join(lines)

    system = (
        "/no_think\n"
        "You read a student's whole paper and identify the specific claims that "
        "NEED an external citation to be credible: factual assertions, "
        "statistics or figures, specific attributions ('X argued that…'), "
        "definitions of established concepts, and historical facts. Do NOT flag "
        "the student's own thesis, opinions, analysis, transitions, or topic "
        "sentences that carry no external fact.\n"
        "For each claim, return the block id it sits in and an EXACT verbatim "
        "quote — a single sentence or clause copied CHARACTER-FOR-CHARACTER from "
        "that block (so it can be located). Do not paraphrase the quote.\n"
        f"Return at most {_MAX_CLAIMS} of the most citation-worthy claims. "
        'Output ONLY JSON: {"claims":[{"block_id":str,"quote":str,'
        '"why":"why it needs a source"}]}. If none need citations, {"claims":[]}.'
    )
    user = (f"Paper (each block prefixed with its id):\n\n{doc_view}\n\n"
            "Return ONLY the JSON object.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=1400, temperature=0.1)
    except QwenError as e:
        logger.warning("autocite extract failed: %s", e)
        return {"claims": []}

    raw = b.get("claims") if isinstance(b, dict) else None
    if not isinstance(raw, list):
        return {"claims": []}

    by_id = {bl["id"]: (bl.get("text") or "") for bl in body}
    claims: list[dict] = []
    seen: set[tuple] = set()
    for c in raw:
        if not isinstance(c, dict):
            continue
        bid = str(c.get("block_id") or "").strip()
        quote = str(c.get("quote") or "").strip()
        if not bid or len(quote) < 12 or bid not in by_id:
            continue
        text = by_id[bid]
        if quote not in text:                       # not verbatim → drop, never guess
            continue
        if _already_cited(text, quote):             # idempotency
            continue
        key = (bid, quote)
        if key in seen:
            continue
        seen.add(key)
        claims.append({"block_id": bid, "quote": quote,
                       "why": str(c.get("why") or "").strip()})
        if len(claims) >= _MAX_CLAIMS:
            break
    logger.info("autocite: %d citable claims extracted", len(claims))
    return {"claims": claims}


async def research_node(state: AutociteState) -> dict:
    claims = state.get("claims") or []
    if not claims:
        return {"decisions": []}
    sem = asyncio.Semaphore(_RESEARCH_CONCURRENCY)

    async def one(claim: dict) -> dict:
        async with sem:
            try:
                res = await predict_citation(
                    email=state["email"], text=claim["quote"],
                    course_lms_id=state.get("course_lms_id"),
                    assignment_lms_id=state.get("assignment_lms_id"))
            except QwenError as e:
                logger.debug("autocite research failed for a claim: %s", e)
                return {"claim": claim, "chosen": None}
            return {"claim": claim, "chosen": res.get("chosen")}

    decisions = await asyncio.gather(*[one(c) for c in claims])
    return {"decisions": list(decisions)}


def _token(source_id: str, locator: str) -> str:
    loc = (locator or "").strip()
    return f"[[cite:{source_id}|{loc}]]" if loc else f"[[cite:{source_id}]]"


async def apply_node(state: AutociteState) -> dict:
    blocks = [dict(b) for b in (state.get("blocks") or [])]
    by_id = {b["id"]: b for b in blocks if b.get("id")}
    sources = [dict(s) for s in (state.get("sources") or []) if s.get("id")]
    existing = {s["id"] for s in sources}

    cited: list[dict] = []
    unsupported: list[dict] = []

    for d in state.get("decisions") or []:
        claim = d["claim"]
        chosen = d.get("chosen")
        blk = by_id.get(claim["block_id"])
        if not chosen or not blk:
            unsupported.append({"quote": claim["quote"], "why": claim.get("why", "")})
            continue
        src = dict(chosen.get("source") or {})
        sid = str(src.get("id") or "").strip()
        if not sid:
            unsupported.append({"quote": claim["quote"], "why": claim.get("why", "")})
            continue

        text = blk.get("text") or ""
        pos = text.find(claim["quote"])
        if pos == -1 or _already_cited(text, claim["quote"]):
            # Block changed under us, or already cited — skip cleanly.
            continue
        insert_at = pos + len(claim["quote"])
        blk["text"] = (text[:insert_at] + " "
                       + _token(sid, chosen.get("locator", ""))
                       + text[insert_at:])

        if sid not in existing:
            src["id"] = sid
            sources.append(src)
            existing.add(sid)
        cited.append({
            "quote": claim["quote"],
            "source_id": sid,
            "label": chosen.get("label") or src.get("title"),
            "tier": chosen.get("tier"),
            "tier_label": chosen.get("tier_label"),
            "why": chosen.get("why", ""),
        })

    report = {
        "scanned_claims": len(state.get("claims") or []),
        "cited": cited,
        "unsupported": unsupported,
    }
    logger.info("autocite: applied %d citations, %d claims unsupported",
                len(cited), len(unsupported))
    return {"blocks": blocks, "sources": sources, "report": report}


def _route_after_extract(state: AutociteState) -> str:
    return "research" if state.get("claims") else "apply"


def _build_graph():
    g = StateGraph(AutociteState)
    g.add_node("extract", extract_claims_node)
    g.add_node("research", research_node)
    g.add_node("apply", apply_node)
    g.add_edge(START, "extract")
    g.add_conditional_edges("extract", _route_after_extract,
                            {"research": "research", "apply": "apply"})
    g.add_edge("research", "apply")
    g.add_edge("apply", END)
    return g.compile()


_GRAPH = _build_graph()


async def run_autocite(*, email: str, doc: dict) -> dict:
    """Whole-document citation pass over a loaded doc dict.

    Returns {"blocks", "sources", "report"} — the caller persists them (as a new
    version) and reloads. Writes nothing itself, so it is safe to run against a
    synthetic doc in tests.
    """
    init: AutociteState = {
        "email": email,
        "course_lms_id": doc.get("course_lms_id"),
        "assignment_lms_id": doc.get("assignment_lms_id"),
        "blocks": list(doc.get("blocks") or []),
        "sources": list(doc.get("sources") or []),
    }
    final = await _GRAPH.ainvoke(init)
    return {
        "blocks": final.get("blocks") or init["blocks"],
        "sources": final.get("sources") or init["sources"],
        "report": final.get("report") or {"scanned_claims": 0, "cited": [],
                                           "unsupported": []},
    }
