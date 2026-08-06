"""Public acquisition surfaces — per-school landing pages, sitemap, referrals.

Everything here is PUBLIC (no session) except the mint endpoint. These pages
must never leak tenant data: the only school-specific facts rendered are the
display name and the login slug, both already public on the login flow.
Copy is benefits-only (no tech internals) and every claim maps to a shipped
feature. Landing pages state plainly that Apostles is independent of the
school — implied endorsement would poison the institutional relationship.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.mongo_driver import get_db

router = APIRouter()
logger = logging.getLogger("uvicorn")
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["demo_mode"] = settings.demo_mode

BASE_URL = "https://apostles.realtimedata.ai"
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
_REF_COOKIE = "apx_ref"
_REF_COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


async def _resolve(slug: str) -> dict | None:
    from app.main import _resolve_school_slug
    return await _resolve_school_slug(slug)


@router.get("/for/{school_slug}")
async def school_landing(school_slug: str, request: Request):
    """Public landing page for one school. Alias slugs redirect to the
    canonical /for/<populi-subdomain> URL so search engines see one page."""
    preset = await _resolve(school_slug)
    if not preset:
        return RedirectResponse("/")
    sub = preset["subdomain"]
    if school_slug.lower() != sub:
        return RedirectResponse(f"/for/{sub}", status_code=301)
    name = preset.get("display_name") or ""
    # Unnamed slugs still render (the resolver falls back to the raw
    # subdomain) but are kept out of the index — no junk SEO pages.
    indexable = bool(name)
    try:
        await get_db()["landing_stats"].update_one(
            {"_id": sub},
            {"$inc": {"hits": 1},
             "$set": {"last": datetime.now(timezone.utc).isoformat()}},
            upsert=True)
    except Exception:
        pass
    return templates.TemplateResponse("landing.html", {
        "request": request,
        "school_name": name,
        "slug": sub,
        "indexable": indexable,
        "base_url": BASE_URL,
    })


# ── search-engine surfaces ─────────────────────────────────────────────

_sitemap_cache: tuple[float, str] | None = None


@router.get("/sitemap.xml")
async def sitemap():
    """One URL per named, non-secular school in the seeded institutions
    registry. Cached in-process for an hour."""
    global _sitemap_cache
    if _sitemap_cache and time.monotonic() - _sitemap_cache[0] < 3600:
        return Response(_sitemap_cache[1], media_type="application/xml")
    subs: dict[str, str] = {}
    try:
        cur = get_db()["institutions"].find(
            {"populi_subdomain": {"$exists": True, "$nin": [None, ""]},
             "display_name": {"$exists": True, "$nin": [None, ""]}},
            {"populi_subdomain": 1, "display_name": 1, "tradition_raw": 1})
        async for doc in cur:
            trad = (doc.get("tradition_raw") or "").lower()
            if "secular" in trad:
                continue
            subs.setdefault(doc["populi_subdomain"], doc["display_name"])
    except Exception as e:
        logger.warning("[sitemap] institutions read failed: %s", e)
    urls = [f"{BASE_URL}/"] + [f"{BASE_URL}/for/{s}" for s in sorted(subs)]
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(f"  <url><loc>{u}</loc></url>" for u in urls)
        + "\n</urlset>\n")
    _sitemap_cache = (time.monotonic(), body)
    return Response(body, media_type="application/xml")


# IndexNow domain-ownership key (not a secret — proving ownership IS serving
# it on the domain). Search engines fetch this before honoring submissions.
INDEXNOW_KEY = "b7e4a1c9f2d84e6a9c31d5f7a8b2c4e6"


@router.get(f"/{INDEXNOW_KEY}.txt")
async def indexnow_key():
    return PlainTextResponse(INDEXNOW_KEY + "\n")


@router.get("/robots.txt")
async def robots():
    return PlainTextResponse(
        "User-agent: *\n"
        "Allow: /$\n"
        "Allow: /for/\n"
        "Allow: /s/\n"
        "Disallow: /api/\n"
        "Disallow: /dashboard\n"
        "Disallow: /course\n"
        "Disallow: /material\n"
        "Disallow: /library\n"
        "Disallow: /paper\n"
        "Disallow: /quizlets\n"
        "Disallow: /mastery\n"
        f"Sitemap: {BASE_URL}/sitemap.xml\n")


# ── referral loop ──────────────────────────────────────────────────────
#
# Every signed-in student gets one stable share link (/r/<code>) that lands
# a classmate on their school's landing page; the landing CTA carries them
# into the existing /s/<slug> login. Conversions are recorded at portal
# login (see app/api/portal.py) from the referral cookie.


@router.post("/api/referral/mint")
async def mint_referral(request: Request):
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Sign in first.")
    db = get_db()
    existing = await db["referrals"].find_one({"student_email": email})
    if existing:
        return {"code": existing["_id"], "url": f"{BASE_URL}/r/{existing['_id']}"}
    domain = (request.session.get("university_domain") or "")
    if not domain:
        doc = await db["students"].find_one({"email": email}, {"domain": 1})
        domain = (doc or {}).get("domain") or ""
    sub = domain.split(".", 1)[0] if domain else ""
    from app.schema.tenant_keys import tenant_stamp
    code = secrets.token_urlsafe(6)
    doc = {"_id": code, "subdomain": sub, "clicks": 0,
           "created_at": datetime.now(timezone.utc).isoformat()}
    doc.update(await tenant_stamp(email))
    try:
        await db["referrals"].insert_one(doc)
    except Exception:
        # Raced with ourselves — return whichever code won.
        existing = await db["referrals"].find_one({"student_email": email})
        if existing:
            return {"code": existing["_id"],
                    "url": f"{BASE_URL}/r/{existing['_id']}"}
        raise
    return {"code": code, "url": f"{BASE_URL}/r/{code}"}


@router.get("/r/{code}")
async def referral_redirect(code: str):
    if not _CODE_RE.match(code or ""):
        return RedirectResponse("/")
    db = get_db()
    ref = await db["referrals"].find_one({"_id": code})
    if not ref:
        return RedirectResponse("/")
    try:
        await db["referrals"].update_one({"_id": code}, {"$inc": {"clicks": 1}})
    except Exception:
        pass
    target = f"/for/{ref['subdomain']}" if ref.get("subdomain") else "/"
    resp = RedirectResponse(target)
    resp.set_cookie(_REF_COOKIE, code, max_age=_REF_COOKIE_MAX_AGE,
                    httponly=True, samesite="lax")
    return resp


async def record_referral_conversion(code: str, new_student_email: str) -> None:
    """Called (fail-soft, background) after a successful portal login when
    the browser carried a referral cookie. Idempotent per (code, student)."""
    if not code or not _CODE_RE.match(code):
        return
    db = get_db()
    ref = await db["referrals"].find_one({"_id": code})
    if not ref or ref.get("student_email") == new_student_email:
        return
    from app.schema.tenant_keys import tenant_stamp
    doc = {"referral_code": code,
           "referrer_email": ref.get("student_email"),
           "created_at": datetime.now(timezone.utc).isoformat()}
    doc.update(await tenant_stamp(new_student_email))
    try:
        await db["referral_conversions"].update_one(
            {"referral_code": code, "student_email": new_student_email},
            {"$setOnInsert": doc}, upsert=True)
    except Exception as e:
        logger.warning("[referral] conversion record failed: %s", e)
