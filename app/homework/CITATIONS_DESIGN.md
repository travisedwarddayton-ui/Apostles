# Citation system — design ledger

Goal: help students produce college papers that are **highly relevant AND
cited**, with **zero fabricated sources**. Every non-coursework citation is a
real, DOI-backed work from an index — the model's only job is to *pick* among
real candidates or pick nothing, never to *name* a source from memory.

## Providers (`cite_finder.py`)

| tier | provider     | source of truth                                   |
|------|--------------|---------------------------------------------------|
| 1    | `coursework` | student's ingested course materials (Voyage embed → `ground()`). Preferred. |
| 2    | `academic`   | **Crossref** `works?query.bibliographic=…` — real title/authors/year/DOI, keyless. |

History (2026-07-03):
- **Dropped `find_known_work`** — it asked the LLM to *name* a "real published
  work". That is the fabrication vector; removed entirely.
- **Replaced `find_web`** (DuckDuckGo HTML scrape) with `find_academic`
  (Crossref). `find_web` is kept only as a thin back-compat alias delegating to
  Crossref (still imported by `cite_resolver.py` as a title-verification
  fallback), so that path also yields real DOI-backed sources.

Crossref source records get a **deterministic id** `xr-<sha1(doi|title)[:10]>`
so re-runs dedupe instead of piling up duplicate bibliography entries. Polite
pool: `User-Agent: dio-student/1.0 (mailto:…)`.

`predict_citation(text)` (single-passage, used by `/cite-selection`) gathers
candidates then asks the model to pick the highest-tier one that *genuinely*
supports the passage, or **−1 = cite nothing**. Never forces a citation.

## Whole-document pass (`autocite_graph.py`, `POST /homework/doc/{id}/autocite`)

A real LangGraph `StateGraph`:  **extract → research → apply**

- **extract** — model reads every body block (headings skipped, cap
  `_MAX_BLOCK_CHARS`, logged if truncated) and returns the citable claims
  (facts / stats / attributions / definitions), each anchored to an **exact
  verbatim quote** copied from a block. Skips the student's own thesis /
  opinions / transitions. Drops any claim whose quote isn't a verbatim
  substring, or whose quote is already followed by a `[[cite:` token
  (**idempotency**). Cap `_MAX_CLAIMS`.
- **research** — per claim, fan out (`_RESEARCH_CONCURRENCY`) over
  `predict_citation` → real candidates + pick-or-−1. Same anti-fabrication gate.
- **apply** — insert `[[cite:ID]]` right after each supported quote, add the
  real sources (dedupe by deterministic id), and build an honest report:
  `{scanned_claims, cited:[…], unsupported:[…]}`. Claims with no genuine source
  are **reported as gaps, never given a fabricated citation**.

The graph is **pure** (returns `{blocks, sources, report}`, writes nothing); the
API endpoint owns persistence (same `blocks_json/sources_json` SET as
`/elaborate`) and only writes when `report.cited` is non-empty (no empty version
churn). Purity also makes it testable on a synthetic doc with **no DB writes and
no real student data** — validated 2026-07-03 (Milgram/Asch paragraphs: both
opinion sentences skipped, both facts cited to real Crossref DOIs; re-run =
0 new citations = idempotent).

Frontend: **"📚 cite paper"** button in the doc toolbar (`#hwd-autocite`) →
`hwAutociteDocument()` → re-renders + toasts `cited N · M need a source`.

## Invariants (do not regress)

1. No provider ever *invents* a source. Coursework = student's own; academic =
   Crossref index. Model only selects.
2. `−1` (cite nothing) is always allowed and is the correct answer when no real
   source genuinely supports a claim.
3. Idempotent: re-running `/autocite` cites only newly-added, still-uncited
   claims.
4. Unsupported claims are surfaced honestly, never papered over.
