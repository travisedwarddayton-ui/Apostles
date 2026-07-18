"""Redis-backed per-IP rate limiting for the portal login endpoint.

A student signs in a handful of times; a burst of attempts from one IP is a
brute-force / credential-probe. We count attempts per client IP in a rolling
window and, once the limit trips, block that IP for a cooldown period.

Design notes:
- Client IP comes from CF-Connecting-IP first (the Cloudflare named tunnel sets
  it to the real visitor), then the left-most X-Forwarded-For hop, then the
  socket peer. Behind the tunnel the socket peer is always the tunnel itself, so
  header extraction is mandatory for this to mean anything.
- Fails OPEN: if Redis is unreachable the limiter allows the request (and logs a
  warning). A login limiter must never become a login outage.
- The counter is cleared on a successful credential check, so a legitimate
  student who mistypes a few times and then succeeds is not penalised; only
  sustained failure/abuse reaches the block.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis
from fastapi import HTTPException, Request

from app.config import settings

logger = logging.getLogger(__name__)

_redis: aioredis.Redis | None = None

_ATTEMPTS = "portal_login:attempts:{key}"
_BLOCK = "portal_login:block:{key}"

# A campus NAT puts a whole school behind one IP, and launch looks exactly
# like "many students try at once, a few typo their passwords". So the tight
# limit counts per (ip, account) — credential stuffing on one account — and a
# looser pure-IP ceiling backstops many-account probing from one host.
_IP_BACKSTOP_MULTIPLIER = 5


def _client() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    return _redis


def client_ip(request: Request) -> str:
    """Best-effort real client IP behind the Cloudflare tunnel / proxies."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()   # left-most hop = original client
    return request.client.host if request.client else "unknown"


async def enforce_portal_login_limit(request: Request, username: str = "") -> str:
    """Raise 429 if this client is currently blocked or has just exceeded the
    attempt limit; otherwise count this attempt and return an opaque limiter
    token (pass it to clear_portal_login_limit on a successful credential
    check).

    Fails OPEN on any Redis error."""
    ip = client_ip(request)
    user = (username or "").strip().lower()
    pair = f"{ip}|{user}"
    r = _client()
    try:
        for key in (pair, ip):
            ttl = await r.ttl(_BLOCK.format(key=key))
            if ttl and ttl > 0:
                raise HTTPException(
                    429,
                    "Too many sign-in attempts. Please try again later.",
                    headers={"Retry-After": str(ttl)},
                )

        limits = ((pair, settings.portal_login_max_attempts),
                  (ip, settings.portal_login_max_attempts * _IP_BACKSTOP_MULTIPLIER))
        for key, limit in limits:
            akey = _ATTEMPTS.format(key=key)
            attempts = await r.incr(akey)
            if attempts == 1:
                await r.expire(akey, settings.portal_login_window_seconds)
            if attempts > limit:
                await r.set(_BLOCK.format(key=key), "1",
                            ex=settings.portal_login_block_seconds)
                await r.delete(akey)
                logger.warning(
                    "[rate_limit] portal login blocked key=%s for %ss (>%s attempts)",
                    key, settings.portal_login_block_seconds, limit,
                )
                raise HTTPException(
                    429,
                    "Too many sign-in attempts. Please try again later.",
                    headers={"Retry-After": str(settings.portal_login_block_seconds)},
                )
    except HTTPException:
        raise
    except Exception as e:  # Redis down / network — never take the login flow down
        logger.warning("[rate_limit] fail-open (redis error): %s", e)
    return pair


async def clear_portal_login_limit(token: str) -> None:
    """Reset the attempt counters after a successful credential check.
    ``token`` is the value enforce_portal_login_limit returned ("ip|user")."""
    try:
        r = _client()
        await r.delete(_ATTEMPTS.format(key=token))
        ip = token.split("|", 1)[0]
        await r.delete(_ATTEMPTS.format(key=ip))
    except Exception:
        pass
