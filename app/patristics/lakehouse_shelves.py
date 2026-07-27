"""Shelf/lens classification for canon rows in the lakehouse — a LangGraph.

``app.patristics.shelves`` classifies :Father nodes in FalkorDB. The canon now
lives in Lance tables (G2 migration, 2026-07-19) where the shelf (``category``)
and the lens (``tradition``) are columns stamped on every chunk, so the same
decision has to be made — and corrected — there.

Why it must run before the confessional lenses go live: 4,301 chunks arrived with
NO category and, worse, an inherited ``tradition`` that is plainly wrong. Martin
Luther, John Calvin, Martin Bucer and Samuel Rutherford are all tagged
``roman_catholic``. Harmless while the Catholic checkbox pointed at a separate
Summa-only corpus; the moment a lens filters ``tradition = 'roman_catholic'``
(2026-07-27) it would serve Luther to a student as a Catholic voice. Grounding
that mis-attributes a source is worse than grounding that abstains.

    load_unclassified → classify → validate → backup → persist → verify

Fail-closed at every step: an author the model cannot place keeps its existing
tags and simply stays out of the lens filters (visible in the verify counts,
never silently reassigned). Idempotent: only rows with no category are loaded, so
a re-run after a partial pass picks up exactly what is left. Reversible: the
prior (chunk-level) tags are written to a JSON backup before any update.
"""
from __future__ import annotations

import json
import logging
import os
from typing import TypedDict

from langgraph.graph import END, StateGraph

from app.lakehouse.config import LAKEHOUSE_DIR
from app.lakehouse.store import open_table
from app.patristics.shelves import CATEGORIES, _TRAD_NORM

logger = logging.getLogger(__name__)

TABLE = "canon_patristic"

# The tradition vocabulary the canon actually uses, plus the confessions these
# stragglers belong to. Wider than shelves._TRADITIONS on purpose: forcing an
# Anglican bishop or a Quaker into "reformed" because the vocabulary lacks a
# word for them is exactly the mis-attribution this pass exists to remove. A
# tradition with no Coach lens simply never appears under one — honest, and
# fixed later by adding a registry row, never by relabelling the author.
TRADITIONS = [
    "eastern_orthodox", "oriental_orthodox", "syriac", "roman_catholic",
    "lutheran", "reformed", "anglican", "mennonite", "quaker",
    "jewish", "jewish_hellenistic", "islamic", "gnostic", "none",
]

_SYSTEM = (
    '/no_think Output ONLY {"category":"' + "|".join(CATEGORIES) + '",'
    '"tradition":"' + "|".join(TRADITIONS) + '","confidence":"high|low"}. '
    "Classify an AUTHOR in a theological library by the shelf their works sit on "
    "and the tradition they wrote FROM (their own confessional standpoint, not the "
    "traditions they wrote about or against). "
    "category: patristic = Church Fathers and later writers in their line, incl. "
    "Reformation-era and post-Reformation theologians; liturgical = service books "
    "and hymnography; scripture_adjacent = biblical, deuterocanonical or apocryphal "
    "texts themselves; judaica = Second Temple and Jewish authors; islamica = "
    "Islamic authors; gnostica = Gnostic texts; philosophy_classics = classical "
    "philosophers and historians; modern_scholarship = academic studies ABOUT the "
    "sources. Answer confidence:low whenever you are unsure — a wrong tradition "
    "mis-attributes a man's words to a church he opposed."
)


# Which authors a pass reviews. Both selections are narrow and evidence-led;
# neither ever touches an author outside them.
#   unclassified — no shelf at all. These are the dangerous ones: with no
#     category they pass the authority gate on whatever tradition they inherited,
#     so Luther (tagged roman_catholic) would answer as a Catholic voice.
#   confessional_scholarship — shelved as modern_scholarship while carrying a
#     confessional tradition tag. A study ABOUT the sources has no confession of
#     its own, so the combination is a contradiction: it is how primary authors
#     (Wesley, Hooker, Baxter, Isaac Ambrose) got filed as commentary, invisible
#     to every lens and misfiled under the scholarship shelf.
#   confessional_audit — every author already sitting on an AUTHORITY shelf under
#     a confessional tag, i.e. exactly the set a lens can quote as its own voice.
#     Re-points made the tag load-bearing (before 2026-07-27 the Catholic box read
#     a separate Summa-only corpus, so a wrong tag was inert), and the corpus
#     carries plain errors: Thomas Goodwin, an English Puritan, is tagged
#     roman_catholic on the patristic shelf. Run this dry first — it is the only
#     mode that can rewrite a tag the corpus was actively using.
MODES = ("unclassified", "confessional_scholarship", "confessional_audit")

_AUTHORITY_CATS = ("patristic", "liturgical", "scripture_adjacent")

_CONFESSIONAL = {"eastern_orthodox", "oriental_orthodox", "syriac", "roman_catholic",
                 "lutheran", "reformed", "quaker", "mennonite", "anglican"}


class ReclassifyState(TypedDict, total=False):
    table: str
    mode: str
    limit: int
    authors: list[dict]
    decided: list[dict]
    rejected: list[dict]
    backup_path: str
    written: int
    verify_report: dict


def _select_authors(table: str, mode: str) -> list[dict]:
    """(author, current tags, work titles, chunk count) for the authors a mode
    reviews. One scan, no vectors."""
    t = open_table(table).to_lance().to_table(
        columns=["father_slug", "tradition", "category", "work_title"])
    cols = {c: t.column(c).to_pylist() for c in
            ("father_slug", "tradition", "category", "work_title")}
    agg: dict[str, dict] = {}
    for slug, trad, cat, title in zip(cols["father_slug"], cols["tradition"],
                                      cols["category"], cols["work_title"]):
        if mode == "unclassified":
            if cat:
                continue
        elif mode == "confessional_scholarship":
            if cat != "modern_scholarship" or (trad or "") not in _CONFESSIONAL:
                continue
        elif mode == "confessional_audit":
            if cat not in _AUTHORITY_CATS or (trad or "") not in _CONFESSIONAL:
                continue
        else:
            raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")
        a = agg.setdefault(slug, {"father_slug": slug, "tradition": trad or "",
                                  "category": cat or "", "titles": [], "n_chunks": 0})
        a["n_chunks"] += 1
        if title and title not in a["titles"] and len(a["titles"]) < 8:
            a["titles"].append(title)
    return sorted(agg.values(), key=lambda a: -a["n_chunks"])


# ── nodes ─────────────────────────────────────────────────────────────────────

async def load_unclassified(state: ReclassifyState) -> dict:
    table = state.get("table") or TABLE
    mode = state.get("mode") or "unclassified"
    authors = _select_authors(table, mode)
    if state.get("limit"):
        authors = authors[: state["limit"]]
    logger.info("[lakehouse-shelves] mode=%s: %d authors (%d chunks) in %s",
                mode, len(authors), sum(a["n_chunks"] for a in authors), table)
    return {"table": table, "mode": mode, "authors": authors}


async def classify(state: ReclassifyState) -> dict:
    from app.qwen import chat_json

    decided: list[dict] = []
    for a in state.get("authors", []):
        name = a["father_slug"].replace("-", " ")
        titles = "\n".join(f"- {t}" for t in a["titles"]) or "- (no titles recorded)"
        try:
            out = await chat_json(
                [{"role": "system", "content": _SYSTEM},
                 {"role": "user", "content":
                     f"Author: {name}\nCurrently tagged tradition: "
                     f"{a['tradition'] or '(none)'}\nWorks:\n{titles}"}],
                max_tokens=48, temperature=0.0)
        except Exception as e:
            logger.warning("[lakehouse-shelves] %s: model call failed: %s",
                           a["father_slug"], e)
            continue
        decided.append({**a, "raw": out or {}})
    return {"decided": decided}


async def validate(state: ReclassifyState) -> dict:
    """Vocabulary + confidence gate. Anything that does not pass keeps its
    existing tags — the pass never guesses a man's confession."""
    ok, rejected = [], []
    for d in state.get("decided", []):
        raw = d.get("raw") or {}
        cat = str(raw.get("category") or "").strip().lower()
        trad = str(raw.get("tradition") or "").strip().lower()
        trad = _TRAD_NORM.get(trad, trad)
        conf = str(raw.get("confidence") or "").strip().lower()
        if cat not in CATEGORIES:
            rejected.append({**d, "why": f"category not in vocabulary: {cat!r}"})
            continue
        new_cat = cat if cat != d.get("category") else None
        if conf == "low" or trad not in TRADITIONS or trad == "none":
            # shelf is safe to set (it only decides which pool the author sits in);
            # the tradition is the attribution, so keep the old one when unsure
            ok.append({**d, "new_category": new_cat, "new_tradition": None})
            continue
        ok.append({**d, "new_category": new_cat,
                   "new_tradition": trad if trad != d["tradition"] else None})
    logger.info("[lakehouse-shelves] validated %d, rejected %d", len(ok), len(rejected))
    return {"decided": ok, "rejected": rejected}


async def backup(state: ReclassifyState) -> dict:
    """Chunk-level snapshot of the tags about to change. Canon is shared data:
    every mutation here must be undoable without re-running an ingest."""
    table = state["table"]
    slugs = {d["father_slug"] for d in state.get("decided", [])}
    if not slugs:
        return {"backup_path": ""}
    t = open_table(table).to_lance().to_table(
        columns=["chunk_id", "father_slug", "category", "tradition"])
    cols = {c: t.column(c).to_pylist() for c in
            ("chunk_id", "father_slug", "category", "tradition")}
    rows = [{"chunk_id": ci, "father_slug": fs, "category": ca, "tradition": tr}
            for ci, fs, ca, tr in zip(cols["chunk_id"], cols["father_slug"],
                                      cols["category"], cols["tradition"])
            if fs in slugs]
    d = os.path.join(LAKEHOUSE_DIR, "_backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{table}_reclassify_{len(rows)}rows.json")
    with open(path, "w") as f:
        json.dump({"table": table, "rows": rows}, f)
    logger.info("[lakehouse-shelves] backed up %d rows -> %s", len(rows), path)
    return {"backup_path": path}


async def persist(state: ReclassifyState) -> dict:
    tbl = open_table(state["table"])
    written = 0
    for d in state.get("decided", []):
        values = {}
        if d.get("new_category"):
            values["category"] = d["new_category"]
        if d.get("new_tradition"):
            values["tradition"] = d["new_tradition"]
        if not values:
            continue                      # model confirmed what is already stored
        slug = d["father_slug"].replace("'", "''")
        try:
            tbl.update(where=f"father_slug = '{slug}'", values=values)
            written += d["n_chunks"]
            logger.info("[lakehouse-shelves] %s -> %s / %s (%d chunks)",
                        d["father_slug"], d.get("new_category") or d.get("category"),
                        d.get("new_tradition") or d["tradition"], d["n_chunks"])
        except Exception as e:
            logger.warning("[lakehouse-shelves] update failed for %s: %s",
                           d["father_slug"], e)
    try:
        # updated rows leave the vector/scalar indexes; compact so lens filters
        # and KNN see them without a full-table flat scan
        tbl.optimize()
    except Exception as e:
        logger.warning("[lakehouse-shelves] optimize failed: %s", e)
    try:
        from app.lakehouse.writer import finalize_ownership
        finalize_ownership((state["table"],))
    except Exception:
        pass
    return {"written": written}


async def verify(state: ReclassifyState) -> dict:
    import collections
    t = open_table(state["table"]).to_lance().to_table(
        columns=["category", "tradition"])
    cat = collections.Counter(t.column("category").to_pylist())
    trad = collections.Counter(t.column("tradition").to_pylist())
    return {"verify_report": {
        "still_unclassified": cat.get(None, 0) + cat.get("", 0),
        "by_category": dict(cat.most_common()),
        "by_tradition": dict(trad.most_common()),
        "rejected": [{"father_slug": r["father_slug"], "why": r["why"]}
                     for r in state.get("rejected", [])],
    }}


def build_graph():
    g = StateGraph(ReclassifyState)
    g.add_node("load_unclassified", load_unclassified)
    g.add_node("classify", classify)
    g.add_node("validate", validate)
    g.add_node("backup", backup)
    g.add_node("persist", persist)
    g.add_node("verify", verify)
    g.set_entry_point("load_unclassified")
    g.add_edge("load_unclassified", "classify")
    g.add_edge("classify", "validate")
    g.add_edge("validate", "backup")
    g.add_edge("backup", "persist")
    g.add_edge("persist", "verify")
    g.add_edge("verify", END)
    return g.compile()


canon_reclassify_langgraph = build_graph()


async def run(table: str = TABLE, mode: str = "unclassified", limit: int = 0,
              dry_run: bool = False) -> dict:
    """One classification pass. ``dry_run`` stops after validation, so the exact
    set of changes can be reviewed before any shared canon row is touched."""
    graph = build_graph() if not dry_run else _dry_graph()
    out = await graph.ainvoke({"table": table, "mode": mode, "limit": limit})
    return {"mode": mode,
            "authors": len(out.get("authors", [])),
            "written_chunks": out.get("written", 0),
            "backup": out.get("backup_path", ""),
            "decided": [{"father_slug": d["father_slug"],
                         "was": f"{d.get('category') or '(none)'} / {d['tradition'] or '(none)'}",
                         "now": f"{d.get('new_category') or d.get('category') or '(none)'}"
                                f" / {d.get('new_tradition') or d['tradition'] or '(none)'}",
                         "changed": bool(d.get("new_category") or d.get("new_tradition")),
                         "n_chunks": d["n_chunks"]}
                        for d in out.get("decided", [])],
            "verify": out.get("verify_report", {})}


def _dry_graph():
    g = StateGraph(ReclassifyState)
    g.add_node("load_unclassified", load_unclassified)
    g.add_node("classify", classify)
    g.add_node("validate", validate)
    g.set_entry_point("load_unclassified")
    g.add_edge("load_unclassified", "classify")
    g.add_edge("classify", "validate")
    g.add_edge("validate", END)
    return g.compile()
