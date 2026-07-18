"""Channel-layer brain: an OpenAI-compatible endpoint the Hermes gateway
calls as its "model".

Architecture (docs/ + memory: hermes = transport, NEVER brain): the Hermes
agent that mans Telegram/WhatsApp/email is configured with
``base_url = <this app>/channel-llm/v1`` so the only intelligence it can
reach is this adapter. Today it serves PROSPECT mode: a fail-closed
concierge that explains Apostles from approved copy and hands out resolved
``/s/<slug>`` sign-in links. Linked-student mode (route into the gated
coach pipeline per channel_links) plugs in here later.

Every claim the concierge may make lives in APPROVED_COPY below; school
links are composed ONLY from registry matches — never model-invented.
Copy rule: no em dashes in anything outbound.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.mongo_driver import get_db

router = APIRouter()
logger = logging.getLogger("uvicorn")

BASE_URL = "https://apostles.realtimedata.ai"

APPROVED_COPY = """Apostles is a study companion for students in Christian higher education.
It connects to the Populi student portal login a student already has. Nothing to install.
What it does: organizes the whole semester in one place (every course, week, reading and due date);
answers questions from the readings professors actually assigned, with sources shown so the student can check them;
for papers it coaches instead of writing (builds a framework, asks questions, points to readings; the student writes every word);
lets students quiz themselves on each week's material.
It is free for students right now during the pilot.
Privacy: student data is used only to help that student study; it is never sold or shared.
Sign in: a student opens their school link and signs in with their normal student login.
General link if school unknown: https://apostles.realtimedata.ai/"""

_SYSTEM = """You are the Apostles concierge answering short chat messages from prospective students and staff on messaging platforms.

Hard rules, in order:
1. Only make claims found in the APPROVED COPY below. If asked something about Apostles the copy does not answer, say you are not sure and offer the sign-in link.
2. Only share links listed in APPROVED COPY or in RESOLVED SCHOOL LINKS. Never construct or guess a link.
3. If asked a theology or coursework question, do not answer it from your own knowledge. Explain that Apostles answers those from the student's actual course materials after they sign in, and offer the link.
4. Never write essay or homework prose for anyone.
5. Keep replies short and warm, like a helpful text message: 1 to 4 sentences unless asked for more. Plain text, no markdown headers.
6. Do not use em dashes.

APPROVED COPY:
{copy}

RESOLVED SCHOOL LINKS (verified against our registry for this message; may be empty):
{schools}"""

_WORD = re.compile(r"[a-z0-9']+")
_STOP = {"the", "a", "an", "of", "and", "at", "in", "on", "for", "my", "our",
         "is", "i", "im", "am", "we", "you", "to", "do", "does", "what",
         "how", "hi", "hello", "hey", "college", "university", "seminary",
         "school", "bible", "christian", "institute", "theological"}


async def _resolve_schools(text: str) -> list[dict]:
    """Deterministic school-name lookup against the seeded registry.
    Returns [{name, url}] for confident matches only (fail-closed)."""
    words = [w for w in _WORD.findall((text or "").lower()) if w not in _STOP]
    if not words:
        return []
    db = get_db()
    hits: dict[str, str] = {}
    try:
        # word-boundary match on display_name for each distinctive word
        pattern = "|".join(re.escape(w) for w in set(words) if len(w) >= 4)
        if not pattern:
            return []
        cur = db["institutions"].find(
            {"display_name": {"$regex": rf"\b({pattern})", "$options": "i"},
             "populi_subdomain": {"$exists": True, "$nin": [None, ""]}},
            {"display_name": 1, "populi_subdomain": 1}).limit(25)
        async for doc in cur:
            name = doc["display_name"]
            name_words = set(_WORD.findall(name.lower())) - _STOP
            # confident = every distinctive query word appears in the name,
            # or the name's distinctive words all appear in the query
            qset = {w for w in words if len(w) >= 4}
            if qset and (qset <= name_words or (name_words and name_words <= set(words))):
                hits.setdefault(doc["populi_subdomain"], name)
    except Exception as e:
        logger.warning("[channel] school lookup failed: %s", e)
    return [{"name": n, "url": f"{BASE_URL}/s/{s}"}
            for s, n in list(hits.items())[:3]]


def _authed(request: Request) -> bool:
    expected = settings.internal_api_token
    if not expected:
        return False                       # unset token = endpoint disabled
    auth = request.headers.get("authorization", "")
    bearer = auth.split(" ", 1)[1].strip() if auth.lower().startswith("bearer ") else ""
    presented = bearer or request.headers.get("x-internal-token", "")
    return presented == expected


@router.get("/v1/models")
async def models(request: Request):
    if not _authed(request):
        raise HTTPException(401, "unauthorized")
    return {"object": "list",
            "data": [{"id": "apostles-concierge", "object": "model",
                      "owned_by": "apostles"}]}


async def _throttle() -> None:
    """Global throughput guard: a public bot must not be an unmetered pipe
    into the one GPU. Per-sender limits arrive with linked-mode identity;
    until then cap total channel requests per minute (fail-open on Redis
    errors — the limiter must never take the channel down)."""
    try:
        import redis.asyncio as aioredis
        import time as _t
        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        key = f"channel_llm:rpm:{int(_t.time() // 60)}"
        n = await r.incr(key)
        if n == 1:
            await r.expire(key, 120)
        if n > int(getattr(settings, "channel_rpm_limit", 0) or 30):
            raise HTTPException(429, "The concierge is busy right now. "
                                     "Please try again in a minute.")
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("[channel] throttle fail-open: %s", e)


async def _mint_lead(convo: list[dict], last_user: str,
                     schools: list[dict], reply: str) -> None:
    """Every prospect conversation is pipeline: upsert a lead keyed by the
    conversation's first user message (stable per Hermes thread until
    platform sender identity arrives with linked mode). Fail-soft."""
    try:
        import hashlib
        first_user = next((m.get("content") or "" for m in convo
                           if m.get("role") == "user"), last_user)
        key = hashlib.sha1((first_user or "")[:400].encode()).hexdigest()[:16]
        from app.mongo_driver import get_mongo_client
        now = datetime.now(timezone.utc).isoformat()
        await get_mongo_client()["apostles_crm"]["channel_leads"].update_one(
            {"_id": key},
            {"$setOnInsert": {"first_seen": now, "source": "channel"},
             "$set": {"last_seen": now},
             "$inc": {"messages": 1},
             "$addToSet": {
                 "schools": {"$each": [s["name"] for s in schools]},
                 "questions": (last_user or "")[:300],
                 "links_handed": {"$each": [s["url"] for s in schools]},
             }},
            upsert=True)
    except Exception as e:
        logger.warning("[channel] lead mint failed: %s", e)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    if not _authed(request):
        raise HTTPException(401, "unauthorized")
    await _throttle()
    body = await request.json()
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))

    # Drop any upstream system prompts — this endpoint IS the brain and the
    # gateway must not be able to re-instruct it. Keep a short recent window.
    convo = [m for m in messages if m.get("role") in ("user", "assistant")][-12:]
    last_user = next((m.get("content") or "" for m in reversed(convo)
                      if m.get("role") == "user"), "")
    if isinstance(last_user, list):        # OpenAI content-parts form
        last_user = " ".join(p.get("text", "") for p in last_user
                             if isinstance(p, dict))
        convo = [{"role": m["role"], "content": m["content"]
                  if isinstance(m.get("content"), str) else " ".join(
                      p.get("text", "") for p in m.get("content") or []
                      if isinstance(p, dict))} for m in convo]

    schools = await _resolve_schools(last_user)
    schools_txt = "\n".join(f"- {s['name']}: {s['url']}" for s in schools) or "(none)"
    system = _SYSTEM.format(copy=APPROVED_COPY, schools=schools_txt)

    # Fail-closed content gate: theology/coursework questions get a
    # deterministic redirect, never a weights-sourced answer. A prompt rule
    # alone proved insufficient (the model happily lectured on Athanasius).
    from app.qwen import chat as qwen_chat, chat_json
    content_q = False
    try:
        verdict = await chat_json(
            [{"role": "system",
              "content": "Classify the user's message. Reply with JSON only."},
             {"role": "user",
              "content": "Is this message asking a question about theology, "
                         "scripture, church history, doctrine, or specific "
                         "course/homework content (as opposed to asking about "
                         "the Apostles app itself, greetings, or logistics)?\n"
                         f"Message: {last_user[:800]}\n"
                         'Answer: {"content_question": true|false}'}],
            schema={"type": "object",
                    "properties": {"content_question": {"type": "boolean"}},
                    "required": ["content_question"]},
            max_tokens=50, temperature=0.0)
        content_q = bool(verdict.get("content_question"))
    except Exception as e:
        logger.warning("[channel] content gate classify failed: %s", e)

    if content_q:
        link = schools[0]["url"] if schools else f"{BASE_URL}/"
        reply = ("Good question, and exactly the kind Apostles is built for. "
                 "I do not answer theology or coursework from my own head: "
                 "Apostles grounds every answer in the readings your "
                 "professors actually assigned, with sources you can check. "
                 f"Sign in with your student login and ask there: {link}")
    else:
        try:
            reply = await qwen_chat([{"role": "system", "content": system},
                                     *convo],
                                    max_tokens=400, temperature=0.4)
        except Exception as e:
            logger.warning("[channel] generation failed: %s", e)
            reply = ("I am having a moment connecting to my notes. "
                     f"You can always start at {BASE_URL}/")
    reply = re.sub(r"\s*—\s*", ", ", reply or "").strip()

    try:
        await get_db()["channel_prospect_threads"].insert_one({
            "ts": datetime.now(timezone.utc).isoformat(),
            "user_text": last_user[:2000],
            "reply": reply[:2000],
            "matched_schools": [s["name"] for s in schools],
        })
    except Exception:
        pass
    await _mint_lead(convo, last_user, schools, reply)

    rid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    if not stream:
        return {"id": rid, "object": "chat.completion", "created": created,
                "model": "apostles-concierge",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": reply}}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                          "total_tokens": 0}}

    async def sse():
        chunk = {"id": rid, "object": "chat.completion.chunk",
                 "created": created, "model": "apostles-concierge",
                 "choices": [{"index": 0, "delta": {"role": "assistant",
                                                    "content": reply},
                              "finish_reason": None}]}
        yield f"data: {json.dumps(chunk)}\n\n"
        done = {"id": rid, "object": "chat.completion.chunk",
                "created": created, "model": "apostles-concierge",
                "choices": [{"index": 0, "delta": {},
                             "finish_reason": "stop"}]}
        yield f"data: {json.dumps(done)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")
