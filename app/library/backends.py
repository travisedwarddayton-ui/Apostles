"""Logos connect backend — headless-session flow (owner-chosen).

Connect = drive the Faithlife sign-in in the agents-service OpenClaw browser
with the student's own credentials (entered on the /library form, passed
straight through — never stored, never shown to an LLM). The login returns the
owned-resource CATALOG only. We store that catalog as *available* (pending the
student's approval); NOTHING enters the student's library until they approve a
specific book. This is deliberate: a student may own ~500 Logos resources and
we don't bulk-scrape — the student curates what Barnabas may use.

Catalog shape is Logos-internal + undocumented, so we parse defensively and
keep the raw payload for auditing/field-mapping. We never fabricate entries.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.config import settings
from app.mongo_driver import get_db
from app.library import logos

logger = logging.getLogger(__name__)

_CONNECTIONS = "logos_connections"


async def connect_with_credentials(student_email: str, logos_email: str,
                                   logos_password: str) -> dict[str, Any]:
    """Log in via the agents service and stash the available catalog.

    Returns {ok, available_count} or {ok: False, message, mfa_pending?}.
    """
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r = await client.post(
                f"{settings.agent_service_url}/session/logos-login",
                json={"student_email": student_email,
                      "logos_email": logos_email,
                      "logos_password": logos_password})
        data = r.json()
    except Exception as e:
        logger.exception("logos-login call failed")
        return {"ok": False, "message": f"Could not reach the login service: {e}"}

    if not data.get("ok"):
        if data.get("mfaPending"):
            return {"ok": False, "mfa_pending": True,
                    "message": "Logos asked for a verification code. 2FA isn't wired yet — "
                               "try an account/app-password without 2FA, or tell me to add the code step."}
        return {"ok": False, "message": data.get("error") or "Logos sign-in did not complete."}

    catalog = _parse_catalog(data.get("catalogRaw"))
    # Persist the connection + AVAILABLE catalog + the session cookies (so the
    # Library "Sync" button can re-fetch later without a re-login). Preserve
    # approved_ids if reconnecting.
    existing = await get_db()[_CONNECTIONS].find_one({"_id": student_email}) or {}
    await get_db()[_CONNECTIONS].update_one(
        {"_id": student_email},
        {"$set": {"status": "connected",
                  "account_label": data.get("accountLabel") or logos_email,
                  "available": catalog,
                  "catalog_raw": (data.get("catalogRaw") or "")[:200000],
                  "cookies": data.get("cookies") or [],
                  "approved_ids": existing.get("approved_ids", [])}},
        upsert=True,
    )
    return {"ok": True, "available_count": len(catalog)}


async def resync(student_email: str) -> dict[str, Any]:
    """Re-fetch the catalog with the stored session (no re-login) — the
    Library 'Sync' button, for when the student buys a new book. New books
    land in `available` awaiting approval; nothing is auto-added."""
    conn = await get_db()[_CONNECTIONS].find_one({"_id": student_email})
    if not conn:
        return {"ok": False, "message": "Connect your Logos account first."}
    cookies = conn.get("cookies") or []
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r = await client.post(
                f"{settings.agent_service_url}/session/logos-catalog",
                json={"cookies": cookies})
        data = r.json()
    except Exception as e:
        logger.exception("logos-catalog resync failed")
        return {"ok": False, "message": f"Could not reach the library service: {e}"}
    if not data.get("ok"):
        if data.get("error") == "session_expired":
            return {"ok": False, "reconnect": True,
                    "message": "Your Logos session expired — please reconnect."}
        return {"ok": False, "message": data.get("error") or "Sync failed."}

    catalog = _parse_catalog(data.get("catalogRaw"))
    prev = {r["resource_id"] for r in (conn.get("available") or [])}
    approved = set(conn.get("approved_ids") or [])
    known = prev | approved
    new_count = sum(1 for r in catalog if r["resource_id"] not in known)
    await get_db()[_CONNECTIONS].update_one(
        {"_id": student_email},
        {"$set": {"available": catalog,
                  "catalog_raw": (data.get("catalogRaw") or "")[:200000]}})
    return {"ok": True, "total": len(catalog), "new": new_count}


def _parse_catalog(raw: str | None) -> list[dict[str, Any]]:
    """Best-effort parse of the Logos library payload into
    [{resource_id, title, author, type, url}]. Unknown shape → [] (never faked).
    The raw is retained on the connection doc for field-mapping."""
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except Exception:
        return []
    # The payload may be a list, or wrap the list under a key. Find the list.
    items: list[Any] | None = None
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        if "__status" in obj or "__error" in obj:
            logger.warning("logos catalog fetch returned %s", obj)
            return []
        for key in ("resources", "items", "records", "library", "data", "entries"):
            if isinstance(obj.get(key), list):
                items = obj[key]
                break
    if not items:
        return []
    from urllib.parse import quote
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        # Confirmed Logos facetedResults item shape (live recon 2026-07-10):
        # resourceId, title, authors[], resourceTypeDisplayName, coverUrl.
        rid = _first(it, "resourceId", "id", "logosResourceId")
        title = _first(it, "title", "abbreviatedTitle", "name")
        if not rid and not title:
            continue
        rid = str(rid or title)
        url = it.get("url") or f"https://app.logos.com/books/{quote(rid, safe='')}"
        out.append({
            "resource_id": rid,
            "title": title or "Untitled",
            "author": _first(it, "authors", "author", "creator") or "",
            "type": _first(it, "resourceTypeDisplayName", "resourceType", "kind") or "",
            "url": url,
            "cover": it.get("coverUrl") or "",
        })
    return out


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if isinstance(v, list) and v:
            return ", ".join(str(x) for x in v[:3])
        if v:
            return v
    return None


async def list_available(student_email: str) -> list[dict[str, Any]]:
    """Books in the account that the student has NOT yet approved into their
    library (available - approved)."""
    doc = await get_db()[_CONNECTIONS].find_one({"_id": student_email})
    if not doc:
        return []
    approved = set(doc.get("approved_ids") or [])
    return [r for r in (doc.get("available") or []) if r.get("resource_id") not in approved]


async def approve_resources(student_email: str, resource_ids: list[str]) -> dict[str, Any]:
    """Promote the student-approved books into their library (metadata +
    projection). Full resource text is a separate, flag-gated step."""
    doc = await get_db()[_CONNECTIONS].find_one({"_id": student_email})
    if not doc:
        return {"ok": False, "message": "Connect your Logos account first."}
    by_id = {r["resource_id"]: r for r in (doc.get("available") or [])}
    chosen = [by_id[i] for i in resource_ids if i in by_id]
    if not chosen:
        return {"ok": False, "message": "None of those resources are in your available catalog."}

    from app.sync.logos_library_graph import sync_approved
    result = await sync_approved(student_email, chosen)

    approved = set(doc.get("approved_ids") or [])
    approved.update(r["resource_id"] for r in chosen)
    await get_db()[_CONNECTIONS].update_one(
        {"_id": student_email}, {"$set": {"approved_ids": list(approved)}})
    return {"ok": True, "approved": len(chosen),
            "projected": result.get("projected", 0)}
