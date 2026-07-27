"""Source registry — the data-driven catalog of grounding pools.

A **Source** is a pool the Coach can ground an answer in. It is *data*, not
control flow: adding a Reformed or Lutheran corpus is a new registry row, never an
``if denomination == ...`` branch (NO OVERFITTING). Two kinds:

  * ``coursework`` — the student's OWN entitled reading material (their per-student
    graph today; the institution shared corpus after the dedup migration). Always
    private to the student.
  * ``corpus`` — a shared, same-shape reference corpus in its own FalkorDB graph
    (``patristic_data``, ``western_data``, future ``reformed_data`` …), searched
    via app.patristics.schema.semantic_search(graph_name=...).

The institution config decides which sources are *available* + default-on (the
ceiling); the student's saved selection decides which are *enabled*. Active =
available ∩ enabled. This module owns the catalog + the resolver that intersects
the two dials; it does no retrieval itself (the Coach graph does).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Source:
    key: str                 # stable id persisted in student config — never rename
    label: str               # UI checkbox label
    kind: str                # "coursework" | "corpus"
    description: str = ""     # one line under the checkbox
    graph_name: str | None = None   # corpus graph; None for coursework
    graph_names: tuple = ()   # ADDITIONAL corpora unioned with graph_name. A lens is
                              # a tradition, not a database: the same tradition's
                              # voices can sit in several corpora (Catholic = the
                              # Latin Fathers in patristic_data PLUS the Summa in
                              # western_data).
    tradition: str | None = None     # eastern_orthodox | roman_catholic | reformed | ...
    traditions: tuple = ()    # RETRIEVAL filter on the corpus rows. Distinct from
                              # ``tradition`` (which is this lens's identity, used for
                              # labels + comparison sections): one shared corpus holds
                              # every tradition's authors, so a lens must narrow to its
                              # own voices or it answers in everyone's name.
    default_on: bool = True   # checked by default (institution can override)
    locked: bool = False      # student cannot untick (e.g. their own coursework)
    ready: bool = True        # corpus ingested & searchable; False → visible but
                              # unselectable ("in preparation") and NEVER active
    role: str = "authority"   # authority (confessional lens or an authority shelf) |
                              # context (may inform, never norm; excluded from comparison)
    category: str | None = None   # shelf (Father.category) filter inside the corpora

    def corpora(self) -> list:
        """Every corpus this source searches, in order, deduped."""
        out = [self.graph_name] if self.graph_name else []
        for g in self.graph_names:
            if g not in out:
                out.append(g)
        return out


# The catalog. Order = display order. Keys are a persistence contract.
# Institutions expose a SUBSET of these (or add their own corpus rows via config);
# the individual/D2C default is "everything available, coursework locked on".
_REGISTRY: dict[str, Source] = {
    s.key: s for s in [
        Source(
            key="coursework",
            label="My course materials",
            kind="coursework",
            description="Your own assigned readings, assignments, and notes.",
            default_on=True,
            locked=True,   # a student always grounds in their own materials
        ),
        # Confessional lenses. Travis (2026-07-11): the DEFAULT is the
        # student's own materials only — a lens is a deliberate choice (or
        # the school's inferred tradition). Two or more lenses → the Coach
        # produces a per-tradition comparison (coach_graph does this).
        Source(
            key="patristic_eastern",
            label="Orthodox",
            kind="corpus",
            description="Eastern Church Fathers — Chrysostom, Basil, Gregory of Nyssa, the Philokalia.",
            graph_name="patristic_data",
            tradition="eastern_orthodox",
            traditions=("eastern_orthodox",),
            default_on=False,
        ),
        Source(
            key="oriental_orthodox",
            label="Oriental Orthodox",
            kind="corpus",
            description="The Syriac and non-Chalcedonian East — Aphrahat, Narsai, Michael the Syrian.",
            graph_name="patristic_data",
            tradition="oriental_orthodox",
            traditions=("oriental_orthodox", "syriac"),
            default_on=False,
        ),
        Source(
            key="western_scholastic",
            label="Catholic",
            kind="corpus",
            description="The Latin Fathers and Scholastics — Augustine, Ambrose, Jerome, Aquinas.",
            # The lens is the TRADITION, not one database: Augustine and the Latin
            # Fathers live in the shared patristic corpus, the Summa in its own.
            # Before 2026-07-27 this box named western_data alone, so ticking
            # "Catholic" returned the Summa and nothing else.
            graph_name="patristic_data",
            graph_names=("western_data",),
            tradition="roman_catholic",
            traditions=("roman_catholic",),
            default_on=False,
        ),
        Source(
            key="protestant_reformed",
            label="Reformed",
            kind="corpus",
            description="The Reformed tradition — Calvin, Bucer, Rutherford, the Puritan divines.",
            graph_name="patristic_data",
            graph_names=("reformed_data",),   # own corpus when one is provisioned
            tradition="reformed",
            traditions=("reformed",),
            default_on=False,
        ),
        Source(
            key="lutheran",
            label="Lutheran",
            kind="corpus",
            description="Luther and the Lutheran confessional writers.",
            graph_name="patristic_data",
            graph_names=("lutheran_data",),
            tradition="lutheran",
            traditions=("lutheran",),
            default_on=False,
        ),
        Source(
            key="radical_reformation",
            label="Radical Reformation",
            kind="corpus",
            description="Anabaptist and Quaker voices — Menno Simons, George Whitehead. A small shelf.",
            graph_name="patristic_data",
            tradition="radical_reformation",
            traditions=("mennonite", "quaker"),
            default_on=False,
        ),
        # ── Authority shelves — not a tradition's lens but its own kind of
        # source. They already ride inside every lens (the authority-category
        # default); as their own box they get dedicated retrieval, for the
        # student whose question IS the liturgy or the deuterocanon.
        Source(
            key="shelf_scripture",
            label="Scripture & Deuterocanon",
            kind="corpus",
            description="The biblical, deuterocanonical and apocryphal texts themselves.",
            graph_name="patristic_data",
            category="scripture_adjacent",
            default_on=False,
        ),
        Source(
            key="shelf_liturgical",
            label="Liturgy & Hymnography",
            kind="corpus",
            description="Service books and hymns — how the Church prays what it believes.",
            graph_name="patristic_data",
            category="liturgical",
            default_on=False,
        ),
        # ── Context shelves — logical sub-clusters of the shared graph
        # (Father.category filter). They may INFORM an answer as clearly
        # labeled background; they never carry authority and never count
        # toward tradition comparison. Default OFF, always.
        Source(
            key="shelf_judaica",
            label="Second Temple & Jewish records",
            kind="corpus",
            description="Philo, Josephus, and Jewish sources — historical context, never authority.",
            graph_name="patristic_data",
            category="judaica",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_philosophy",
            label="Classical antiquity",
            # Labelled from what the corpus ACTUALLY holds (Boethius, Tacitus,
            # Caesar), not the Plato/Aristotle/Stoics the old copy promised and
            # the shelf could not deliver.
            kind="corpus",
            description="Boethius, Tacitus, the Roman historians — the world the Fathers answered.",
            graph_name="patristic_data",
            category="philosophy_classics",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_islamica",
            label="Islamic sources",
            kind="corpus",
            description="Islamic texts the polemical Fathers engaged — context for comparative study.",
            graph_name="patristic_data",
            category="islamica",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_scholarship",
            label="Modern scholarship",
            kind="corpus",
            description="Academic studies about the sources — commentary, never the voice of a tradition.",
            graph_name="patristic_data",
            category="modern_scholarship",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_gnostica",
            label="Gnostic texts",
            kind="corpus",
            description="The texts the Fathers refuted — read them as the Fathers' opponents.",
            graph_name="patristic_data",
            category="gnostica",
            role="context",
            default_on=False,
        ),
    ]
}


# Tradition display metadata (drives the East/West visual split + section order).
# Data, not branches: a new corpus tradition is a row here, never an `if`.
# Order follows the Orthodox-first taxonomy ([[project-apostles-patristic-taxonomy]]).
TRADITION_ORDER = [
    "eastern_orthodox", "oriental_orthodox", "roman_catholic", "lutheran",
    "reformed", "radical_reformation",
]
TRADITION_LABELS = {
    "eastern_orthodox": "Eastern · Orthodox",
    "oriental_orthodox": "Oriental Orthodox",
    "roman_catholic": "Western · Catholic",
    "lutheran": "Lutheran",
    "reformed": "Reformed",
    "radical_reformation": "Radical Reformation",
}


def tradition_label(t: str | None) -> str:
    if not t:
        return "Your course materials"
    return TRADITION_LABELS.get(t, t.replace("_", " ").title())


def order_traditions(traditions: list[str]) -> list[str]:
    return sorted(
        traditions,
        key=lambda t: TRADITION_ORDER.index(t) if t in TRADITION_ORDER else 99,
    )


def all_sources() -> list[Source]:
    return list(_REGISTRY.values())


def get_source(key: str) -> Source | None:
    return _REGISTRY.get(key)


def available_keys(available: list[str] | None) -> list[str]:
    """The institution's available-source keys, filtered to ones we actually know
    about. ``None`` → every registered source (legacy fail-open; only reached when the
    confessional gate is OFF — callers pass an explicit list otherwise)."""
    if available is None:
        return [s.key for s in all_sources()]
    known = set(_REGISTRY)
    return [k for k in available if k in known]


def nonconfessional_keys() -> list[str]:
    """Sources not tied to any confession (coursework / neutral) — always available,
    even fail-closed. A source is *confessional* iff it declares a ``tradition``."""
    return [s.key for s in all_sources() if s.tradition is None]


def keys_for_confessions(confessions: list[str] | None,
                         fail_closed: bool = True) -> list[str]:
    """Source keys a confession set entitles: the non-confessional baseline PLUS every
    corpus whose ``tradition`` is in ``confessions``. Empty/None confessions → the
    baseline only when ``fail_closed`` (the confessional-safety default); otherwise all
    registered sources (legacy fail-open). Result is in registry (display) order."""
    confs = {c for c in (confessions or []) if c}
    if not confs:
        return nonconfessional_keys() if fail_closed else [s.key for s in all_sources()]
    entitled = set(nonconfessional_keys()) | {
        s.key for s in all_sources() if s.tradition in confs}
    return [s.key for s in all_sources() if s.key in entitled]


_GRAPH_PROBE_TTL = 60.0
_graph_probe_cache: dict[tuple, tuple[float, bool]] = {}


def _probe_ready(s: Source) -> bool:
    """Is there anything behind this checkbox, in the store that actually serves
    retrieval? Ask the SAME store the Coach will query, under the SAME predicate:
    a box is offered only when ticking it can return passages.

    Getting this wrong is not cosmetic. Until 2026-07-27 the probe only ever
    counted nodes in FalkorDB, so after the canon moved to the lakehouse every
    corpus box read "in preparation" — including the Orthodox lens at an
    Orthodox school, whose 237k chunks were retrievable the whole time."""
    from app.config import settings
    if getattr(settings, "lakehouse_retrieval", False):
        try:
            from app.lakehouse.retrieval import canon_available, canon_count
            if canon_available(s.graph_name, list(s.graph_names)):
                return canon_count(s.graph_name, list(s.graph_names),
                                   category=s.category,
                                   traditions=list(s.traditions)) > 0
        except Exception:
            return False        # fail closed
    try:
        from app.neo4j_driver import falkor_client
        # Content probe, not key EXISTS: the boot-time index ensure recreates
        # an offloaded corpus as an empty shell, which must still read as
        # not-ready. count(n) is matrix-derived (sub-ms at any graph size).
        for g in s.corpora():
            res = falkor_client.select_graph(g).query("MATCH (n) RETURN count(n)")
            if res.result_set and res.result_set[0][0]:
                return True
    except Exception:
        return False
    return False


def source_is_ready(s: Source) -> bool:
    """A corpus source is ready only if there is live, retrievable material behind
    it right now — the registry flag alone went stale the moment patristic_data
    was offloaded from FalkorDB (2026-07-13) and again when the canon landed in
    the lakehouse (2026-07-19). Fail-closed: probe errors count as absent, so a
    source can never ground an answer against a corpus that isn't there. Probes
    are TTL-cached per (corpora, shelf, lens); provisioning a corpus shows up
    within a minute with no restart."""
    if not s.ready:
        return False
    if not s.corpora():
        return True             # coursework — always the student's own graph
    import time
    ck = (tuple(s.corpora()), s.category, tuple(s.traditions))
    hit = _graph_probe_cache.get(ck)
    if hit and time.monotonic() - hit[0] < _GRAPH_PROBE_TTL:
        return hit[1]
    ok = _probe_ready(s)
    _graph_probe_cache[ck] = (time.monotonic(), ok)
    return ok


def resolve_active(
    available: list[str] | None,
    enabled: list[str] | None,
    default_extra: list[str] | None = None,
) -> list[Source]:
    """Active grounding sources = available ∩ enabled, plus every locked source
    (a student can never turn their own coursework off).

    - ``available``: institution ceiling (None → all registered sources).
    - ``enabled``: the student's checked boxes (None → the institution/registry
      defaults, i.e. every available source whose ``default_on`` is True, plus
      ``default_extra`` — the school's inferred-tradition lens).
    - not-``ready`` sources are NEVER active (visible in the UI as
      "in preparation", but they cannot ground an answer).
    """
    avail = available_keys(available)
    avail_set = set(avail)

    if enabled is None:
        chosen = {k for k in avail if _REGISTRY[k].default_on}
        chosen |= {k for k in (default_extra or []) if k in avail_set}
    else:
        chosen = {k for k in enabled if k in avail_set}

    # locked sources are forced on whenever the institution makes them available
    for k in avail:
        if _REGISTRY[k].locked:
            chosen.add(k)

    return [_REGISTRY[k] for k in avail
            if k in chosen and source_is_ready(_REGISTRY[k])]


def config_view(
    available: list[str] | None,
    enabled: list[str] | None,
    default_extra: list[str] | None = None,
) -> list[dict]:
    """Shape for the UI: every available source with its current checked state and
    whether it is locked. Drives the checkbox panel."""
    avail = available_keys(available)
    active = {s.key for s in resolve_active(available, enabled, default_extra)}
    out: list[dict] = []
    for k in avail:
        s = _REGISTRY[k]
        out.append({
            "key": s.key,
            "label": s.label,
            "description": s.description,
            "kind": s.kind,
            "tradition": s.tradition,
            "checked": k in active,
            "locked": s.locked,
            "ready": source_is_ready(s),
            "role": s.role,
            "category": s.category,
        })
    return out
