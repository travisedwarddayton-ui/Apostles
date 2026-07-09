"""Institution resolution + config, and the per-student source selection.

`institution_id` is the tenant key that scopes the shared reading-material corpus
AND carries the theological-lens config (which sources are available/default-on).

Resolver (fail-closed — dedup only engages when the tenant is CERTAIN):
  1. explicit ``institution_id`` on the student doc            → use it
  2. TODO(P1): Populi tenant of the student's portal login     → ``populi:<tenant>``
  3. the student's email domain IF that domain is a registered
     institution (a doc in the `institutions` collection)      → ``domain:<domain>``
  4. otherwise                                                 → the email itself
     (D2C / individual: each consumer is their own single-tenant, no sharing)

Step 4 is the D2C product mode AND the safe default: we never merge students into
a shared corpus on a guess (personal @gmail.com users stay fully private).
See docs/engineering/institution_level_data_model.md.
"""
from __future__ import annotations

import logging

from app.config import settings
from app.grounding import sources as _sources

logger = logging.getLogger(__name__)


def _institutions_coll():
    from app.mongo_driver import get_db
    return get_db()[settings.mongo_institutions_collection]


def _students_coll():
    from app.mongo_driver import get_students_collection
    return get_students_collection()


def _domain_of(email: str) -> str:
    return (email or "").rsplit("@", 1)[-1].lower().strip()


async def resolve_institution_id(email: str) -> str:
    """Return the tenant key for a student. Fail-closed to the email (private)."""
    if not email:
        return ""
    try:
        doc = await _students_coll().find_one(
            {"email": email},
            {"institution_id": 1, "domain": 1},
        )
    except Exception as e:  # registry unavailable → safest is private
        logger.warning("[institution] student lookup failed for %s: %s", email, e)
        return email

    if doc and doc.get("institution_id"):
        return str(doc["institution_id"])

    # (2) Populi tenant — wired in P1 once the authoritative field is confirmed.

    domain = (doc or {}).get("domain") or _domain_of(email)
    if domain:
        try:
            inst = await _institutions_coll().find_one(
                {"_id": f"domain:{domain}"}, {"_id": 1})
            if inst:
                return f"domain:{domain}"
        except Exception as e:
            logger.warning("[institution] institutions lookup failed (%s): %s", domain, e)

    return email  # D2C / unknown → private single-tenant


async def institution_config(institution_id: str) -> dict:
    """The institution's config doc, or an empty dict (→ every registered source
    available + defaults). Shape (all optional):
        { "_id", "display_name", "mode",
          "available_sources": [source_key, ...],   # None/absent → all
          "default_sources":   [source_key, ...],   # informational
          "traditions": [...], "councils": [...] }
    """
    if not institution_id:
        return {}
    try:
        return await _institutions_coll().find_one({"_id": institution_id}) or {}
    except Exception as e:
        logger.warning("[institution] config lookup failed for %s: %s", institution_id, e)
        return {}


async def student_enabled_sources(email: str) -> list[str] | None:
    """The student's saved checkbox selection (list of source keys), or None if
    they have not configured it yet (→ institution/registry defaults apply)."""
    try:
        doc = await _students_coll().find_one({"email": email}, {"coach_sources": 1})
    except Exception as e:
        logger.warning("[institution] enabled-sources lookup failed for %s: %s", email, e)
        return None
    val = (doc or {}).get("coach_sources")
    return list(val) if isinstance(val, list) else None


async def set_student_enabled_sources(email: str, enabled: list[str]) -> list[str]:
    """Persist the student's selection. Only keys the institution makes AVAILABLE
    are stored (a student cannot enable a source their institution excludes);
    locked sources are always forced on. Returns the stored list."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    available = _sources.available_keys(cfg.get("available_sources"))
    avail_set = set(available)

    stored = [k for k in enabled if k in avail_set]
    for k in available:
        s = _sources.get_source(k)
        if s and s.locked and k not in stored:
            stored.append(k)

    await _students_coll().update_one(
        {"email": email}, {"$set": {"coach_sources": stored}}, upsert=True)
    return stored


async def active_sources_for(email: str):
    """Resolve the student's ACTIVE grounding sources: institution-available ∩
    student-enabled (+ locked). Returns list[Source]."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    enabled = await student_enabled_sources(email)
    return _sources.resolve_active(cfg.get("available_sources"), enabled)


async def coach_config_view(email: str) -> dict:
    """Everything the checkbox UI needs: the available sources with their current
    checked/locked state, plus the resolved institution id."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    enabled = await student_enabled_sources(email)
    return {
        "institution_id": inst_id,
        "display_name": cfg.get("display_name"),
        "sources": _sources.config_view(cfg.get("available_sources"), enabled),
    }
