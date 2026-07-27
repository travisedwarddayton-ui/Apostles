"""Tests for the Coach reference-material checkboxes.

Three layers:
  • pure registry/resolver logic (no I/O);
  • the lakehouse row predicate that turns a checkbox into a scoped query;
  • live tests against the real canon tables, skipped when the lakehouse is
    not mounted.

Run from a cwd WITHOUT the repo .env (pydantic-settings forbids its extra keys):
  cd /tmp && PYTHONPATH=/home/deathstar/code/Apostles \
    LAKEHOUSE_DIR=/mnt/projects/Deathstar-Lakehouse/lance/Apostles \
    pytest /home/deathstar/code/Apostles/tests/test_coach_sources.py
"""

from __future__ import annotations

import pytest

from app.grounding import sources as S
from app.lakehouse.config import CANON_AUTHORITY_CATS


# ── registry shape ────────────────────────────────────────────────────────────

def test_source_keys_are_unique_and_stable():
    keys = [s.key for s in S.all_sources()]
    assert len(keys) == len(set(keys))
    # persistence contract: these keys are stored in students' coach_sources
    for k in ("coursework", "patristic_eastern", "western_scholastic",
              "protestant_reformed"):
        assert S.get_source(k) is not None


def test_corpora_unions_graph_name_and_graph_names():
    """A lens is a tradition, not a database. The Catholic box must search the
    shared patristic corpus AND the Summa corpus — an earlier version replaced
    graph_name with graph_names instead of extending it, which silently reduced
    the lens to the Summa alone."""
    cat = S.get_source("western_scholastic")
    assert cat.corpora() == ["patristic_data", "western_data"]
    assert S.get_source("patristic_eastern").corpora() == ["patristic_data"]
    assert S.get_source("coursework").corpora() == []


def test_every_confessional_lens_filters_by_tradition():
    """A lens that names a shared corpus without a tradition filter would answer
    in every tradition's voice at once."""
    for s in S.all_sources():
        if s.kind == "corpus" and s.tradition:
            assert s.traditions, f"{s.key} has a tradition but no retrieval filter"


def test_context_shelves_are_never_authority():
    for key in ("shelf_judaica", "shelf_philosophy", "shelf_islamica",
                "shelf_scholarship", "shelf_gnostica"):
        s = S.get_source(key)
        assert s.role == "context"
        assert s.tradition is None      # never counts toward a comparison


def test_tradition_labels_cover_every_lens():
    for s in S.all_sources():
        if s.tradition:
            assert s.tradition in S.TRADITION_LABELS, s.tradition
            assert s.tradition in S.TRADITION_ORDER, s.tradition


# ── resolver ──────────────────────────────────────────────────────────────────

def test_locked_source_is_always_active(monkeypatch):
    monkeypatch.setattr(S, "source_is_ready", lambda s: True)
    active = S.resolve_active(available=None, enabled=[])   # student unticked all
    assert "coursework" in {s.key for s in active}


def test_unready_source_is_never_active(monkeypatch):
    monkeypatch.setattr(S, "source_is_ready",
                        lambda s: s.key != "patristic_eastern")
    active = S.resolve_active(available=None, enabled=["coursework", "patristic_eastern"])
    assert "patristic_eastern" not in {s.key for s in active}


def test_student_cannot_enable_beyond_institution_ceiling(monkeypatch):
    monkeypatch.setattr(S, "source_is_ready", lambda s: True)
    active = S.resolve_active(available=["coursework"],
                              enabled=["coursework", "western_scholastic"])
    assert {s.key for s in active} == {"coursework"}


def test_config_view_marks_unready_boxes(monkeypatch):
    monkeypatch.setattr(S, "source_is_ready",
                        lambda s: s.key not in ("lutheran",))
    view = {v["key"]: v for v in S.config_view(None, ["coursework", "lutheran"])}
    assert view["lutheran"]["ready"] is False
    assert view["lutheran"]["checked"] is False   # unready can never be active


# ── the row predicate behind a checkbox ───────────────────────────────────────

def test_pred_defaults_to_authority_shelves_only():
    """Without an explicit shelf, a lens may only speak with the tradition's own
    voice — never in the voice of modern scholarship or of the sources the
    Fathers argued against."""
    from app.lakehouse.retrieval import _canon_pred
    p = _canon_pred(None, ["eastern_orthodox"])
    assert "tradition IN ('eastern_orthodox')" in p
    for c in CANON_AUTHORITY_CATS:
        assert f"'{c}'" in p
    assert "modern_scholarship" not in p


def test_pred_for_a_context_shelf_is_exactly_that_shelf():
    from app.lakehouse.retrieval import _canon_pred
    p = _canon_pred("judaica", None)
    assert p == "category = 'judaica'"


def test_pred_escapes_quotes():
    from app.lakehouse.retrieval import _canon_pred
    assert "''" in _canon_pred("o'brien", None)


def test_canon_tables_extends_rather_than_replaces(monkeypatch):
    from app.lakehouse import retrieval as R
    monkeypatch.setattr(R, "table_exists", lambda n: True)
    assert R._canon_tables("patristic_data", ["western_data"]) == \
        ["canon_patristic", "canon_western"]
    assert R._canon_tables(None, None) == ["canon_patristic"]


def test_canon_tables_skips_unprovisioned(monkeypatch):
    """A corpus that is not on disk is never named in a query (fail closed)."""
    from app.lakehouse import retrieval as R
    monkeypatch.setattr(R, "table_exists", lambda n: n == "canon_patristic")
    assert R._canon_tables("patristic_data", ["reformed_data"]) == ["canon_patristic"]


# ── live canon ────────────────────────────────────────────────────────────────

def _lakehouse_or_skip():
    from app.lakehouse.store import table_exists
    try:
        if not table_exists("canon_patristic"):
            pytest.skip("canon_patristic not provisioned")
    except Exception as e:
        pytest.skip(f"lakehouse unavailable: {e}")


def test_live_every_offered_box_has_material():
    """The invariant behind the readiness probe: a box the UI offers must have
    something to retrieve. Regression guard for 2026-07-27, when the probe asked
    FalkorDB about a canon that had moved to the lakehouse and every corpus box
    went grey."""
    _lakehouse_or_skip()
    from app.lakehouse.retrieval import canon_count
    offered = [s for s in S.all_sources() if s.corpora() and S.source_is_ready(s)]
    assert offered, "no corpus box is offered at all"
    for s in offered:
        n = canon_count(s.graph_name, list(s.graph_names),
                        category=s.category, traditions=list(s.traditions))
        assert n > 0, f"{s.key} is offered but has no rows"


def test_live_lens_returns_only_its_own_tradition():
    """Confessional isolation at the row level: the Orthodox box must not return
    Latin Fathers, and the Catholic box must not return Greek ones."""
    _lakehouse_or_skip()
    from app.lakehouse.store import open_table
    from app.lakehouse.retrieval import _canon_pred
    t = open_table("canon_patristic")
    east = t.search().where(_canon_pred(None, ["eastern_orthodox"])).limit(200).to_list()
    assert east and all(r["tradition"] == "eastern_orthodox" for r in east)
    west = t.search().where(_canon_pred(None, ["roman_catholic"])).limit(200).to_list()
    assert west and all(r["tradition"] == "roman_catholic" for r in west)


def test_live_lens_excludes_context_shelves():
    _lakehouse_or_skip()
    from app.lakehouse.store import open_table
    from app.lakehouse.retrieval import _canon_pred
    rows = open_table("canon_patristic").search().where(
        _canon_pred(None, ["roman_catholic"])).limit(500).to_list()
    assert rows
    assert all(r["category"] in CANON_AUTHORITY_CATS for r in rows)


def test_live_reformers_are_not_catholic_voices():
    """The reclassification pass (app/patristics/lakehouse_shelves.py) exists so
    that filtering tradition='roman_catholic' cannot serve Luther or Calvin as
    Catholic voices. Guard it."""
    _lakehouse_or_skip()
    from app.lakehouse.store import open_table
    t = open_table("canon_patristic")
    for slug, expected in (("martin-luther", "lutheran"),
                           ("john-calvin", "reformed"),
                           ("martin-bucer", "reformed"),
                           ("samuel-rutherford", "reformed")):
        rows = t.search().where(f"father_slug = '{slug}'").limit(5).to_list()
        if not rows:
            continue                     # author absent from this corpus build
        assert all(r["tradition"] == expected for r in rows), slug
        assert all(r["category"] for r in rows), f"{slug} has no shelf"
