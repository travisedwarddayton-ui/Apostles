"""Institution → branding (logo) mapping.

Mirrors ``app/faith_config.py`` / ``app/lms_config.py``: per-institution
variation is **config, never code branches**. Each school renders its OWN logo
in the top nav and the document bar; an unknown institution falls back to the
generic Apostles mark (handled in the templates).

Logos are localized under ``app/templates/static/branding/<domain>.<ext>`` and
served from ``/static`` — no external hotlink at render time (robust + offline,
in the spirit of the "no externals" constraint). To onboard a school:

  1. drop its logo at ``app/templates/static/branding/<domain>.<ext>``
     (or leave ``logo_url`` pointing at any absolute URL), and
  2. add an entry below keyed by the institution's domain.
"""
from __future__ import annotations

from typing import Optional, TypedDict


class Branding(TypedDict):
    name: str          # human-readable institution name (logo alt / nav sub-line)
    logo_url: str      # "/static/..." path (preferred) or absolute URL; "" → Apostles mark


# Source of truth — keyed by institution domain (email domain / university_domain).
BRANDING_BY_INSTITUTION: dict[str, Branding] = {
    "gme.populiweb.com": {
        "name": "GME",
        "logo_url": "/static/branding/gme.populiweb.com.jpg",
    },
}


DEFAULT_BRANDING: Branding = {"name": "", "logo_url": ""}


def branding_for_institution(domain: Optional[str]) -> Branding:
    """Return the institution's branding, or the neutral default (Apostles mark)."""
    if not domain:
        return DEFAULT_BRANDING
    return BRANDING_BY_INSTITUTION.get(domain.lower().strip(), DEFAULT_BRANDING)
