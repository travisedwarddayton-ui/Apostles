"""Telegram chat-native product surface — the excellent-UX bot.

Travis's call (2026-07-19): the Telegram experience stays CHAT based and
must be good enough to pay for. That needs full interaction ownership
(callbacks, tap-through menus, instant quiz grading, native PDF delivery),
so Apostles consumes Telegram's update stream directly via webhook. Hermes
keeps the operator role + cron + other platforms; the Telegram relay
profile must have its telegram platform disabled (webhook and polling are
mutually exclusive).

Flows:
- /start           → welcome + main menu (linked: product; unlinked: concierge)
- text (unlinked)  → concierge via the gated channel brain
- text (linked)    → the real coach on their own graph, captured for the
                     learn-student loop
- 📚 Courses        → course tiles → readings list → tap → native PDF
                     (protect_content, their own entitled materials only)
- 🃏 Quiz           → deck question with answer buttons, graded on tap
- /link CODE       → pair this Telegram account to a student account
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import secrets
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request

from app.config import settings
from app.mongo_driver import get_db, get_mongo_client

router = APIRouter()
logger = logging.getLogger("uvicorn")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_SECRET_ENV = "TELEGRAM_WEBHOOK_SECRET"


async def _tg(method: str, **payload):
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(f"{API}/{method}", json=payload)
        try:
            return r.json()
        except Exception:
            return {"ok": False, "status": r.status_code}


async def _tg_doc(chat_id: int, filename: str, data: bytes, caption: str):
    async with httpx.AsyncClient(timeout=120) as c:
        await c.post(f"{API}/sendDocument",
                     data={"chat_id": str(chat_id), "caption": caption,
                           "protect_content": "true"},
                     files={"document": (filename, io.BytesIO(data))})


async def _typing(chat_id: int):
    await _tg("sendChatAction", chat_id=chat_id, action="typing")


# ── identity ───────────────────────────────────────────────────────────

async def _linked_email(tg_user_id: int) -> str | None:
    doc = await get_db()["channel_links"].find_one(
        {"platform": "telegram", "platform_user_id": str(tg_user_id)})
    return (doc or {}).get("student_email")


async def _try_link(tg_user_id: int, code: str) -> str | None:
    db = get_db()
    row = await db["channel_link_codes"].find_one({"_id": code.strip().upper()})
    if not row:
        return None
    ts = row.get("created_at") or ""
    from datetime import timedelta
    try:
        age_ok = datetime.now(timezone.utc) - datetime.fromisoformat(ts) \
            < timedelta(minutes=30)
    except Exception:
        age_ok = False
    if not age_ok:
        return None
    email = row["student_email"]
    from app.schema.tenant_keys import tenant_stamp
    doc = {"platform": "telegram", "platform_user_id": str(tg_user_id),
           "created_at": datetime.now(timezone.utc).isoformat()}
    doc.update(await tenant_stamp(email))
    await db["channel_links"].update_one(
        {"platform": "telegram", "platform_user_id": str(tg_user_id)},
        {"$set": doc}, upsert=True)
    await db["channel_link_codes"].delete_one({"_id": row["_id"]})
    return email


async def mint_link_code(student_email: str) -> str:
    """Called by the web app ('Connect Telegram') — 30-min single-use code."""
    code = secrets.token_hex(3).upper()
    await get_db()["channel_link_codes"].insert_one(
        {"_id": code, "student_email": student_email,
         "created_at": datetime.now(timezone.utc).isoformat()})
    return code


@router.post("/telegram/link-code")
async def telegram_link_code(request: Request):
    """Web-app button: mint a code and hand back the one-tap deep link."""
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Sign in first.")
    code = await mint_link_code(email)
    return {"code": code,
            "deep_link": f"https://t.me/{BOT_USERNAME}?start=link_{code}"}


# ── product flows ──────────────────────────────────────────────────────

def _menu(linked: bool) -> dict:
    if linked:
        rows = [[{"text": "📚 My courses", "callback_data": "courses"}],
                [{"text": "🃏 Quiz me", "callback_data": "quizmenu"}],
                [{"text": "🌐 Open the full app",
                  "url": "https://apostles.realtimedata.ai/"}]]
    else:
        rows = [[{"text": "🎓 Get my school's sign-in link",
                  "callback_data": "whichschool"}],
                [{"text": "🌐 What is Apostles?",
                  "url": "https://apostles.realtimedata.ai/"}]]
    return {"inline_keyboard": rows}


def _courses(email: str) -> list[tuple[str, str]]:
    from app.neo4j_driver import get_student_graph
    rows = get_student_graph(email).query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
        "WHERE c.is_current RETURN c.lms_id, coalesce(c.code, c.title)",
        {"e": email}).result_set
    return [(str(cid), title) for cid, title in rows]


def _readings(email: str, course_id: str) -> list[tuple[str, str]]:
    from app.neo4j_driver import get_student_graph
    rows = get_student_graph(email).query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->"
        "(c:LMSCourse {lms_id:$c})-[:HAS_RESOURCE]->(r:LMSResource) "
        "WHERE r.mongo_id IS NOT NULL AND r.kind <> 'Lesson Summary' "
        "RETURN r.mongo_id, r.name ORDER BY r.name LIMIT 24",
        {"e": email, "c": course_id}).result_set
    return [(str(m), str(n)) for m, n in rows]


def _fetch_material(mongo_id: str) -> tuple[str, bytes] | None:
    import gridfs
    import pymongo
    from bson import ObjectId
    db = pymongo.MongoClient(settings.mongo_uri)["dio"]
    fs = gridfs.GridFSBucket(db, bucket_name="populi_materials")
    try:
        stream = fs.open_download_stream(ObjectId(mongo_id))
        return stream.filename or "reading.pdf", stream.read()
    except Exception:
        return None


async def _concierge(chat_id: int, text: str) -> str:
    """Unlinked visitors get the same gated channel brain, called in-process
    over HTTP so throttle + lead capture + logging all still apply."""
    try:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                "http://localhost:8000/channel-llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.internal_api_token}"},
                json={"messages": [{"role": "user", "content": text}]})
            return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        logger.warning("[tg] concierge failed: %s", e)
        return ("I am having a moment connecting. You can always start at "
                "https://apostles.realtimedata.ai/")


async def _coach(email: str, text: str) -> str:
    from app.grounding.coach_graph import run_coach
    result = await run_coach(email, text)
    answer = (result or {}).get("answer") or ""
    if not answer:
        answer = ("I could not ground an answer for that in your course "
                  "materials. Try asking about one of your readings or "
                  "assignments.")
    try:
        from app.learning.events import record_interaction
        await record_interaction(email, "telegram_coach", text, answer)
    except Exception:
        pass
    return answer[:3900]


# ── quiz by buttons ────────────────────────────────────────────────────

async def _send_quiz_menu(chat_id: int, email: str):
    rows = [[{"text": t, "callback_data": f"quiz:{cid}"}]
            for cid, t in _courses(email)]
    await _tg("sendMessage", chat_id=chat_id,
              text="Which course shall I quiz you on?",
              reply_markup={"inline_keyboard": rows})


async def _send_quiz_question(chat_id: int, email: str, course_id: str):
    from app.quizlets import deck as deckmod
    d = await deckmod.get_deck(email, course_id)
    cards = d.get("cards") or []
    if not cards:
        await _tg("sendMessage", chat_id=chat_id,
                  text="No quiz material for that course yet.")
        return
    import random
    card = random.choice(cards)
    tag = " · from your conversations" if card.get("conv") else ""
    kb = [[{"text": ch[:60],
            "callback_data": f"ans:{course_id}:{card['qid']}:{i}"}]
          for i, ch in enumerate(card["choices"])]
    await _tg("sendMessage", chat_id=chat_id,
              text=f"🃏 {card['q']}{tag}",
              reply_markup={"inline_keyboard": kb})


async def _grade_answer(chat_id: int, email: str, course_id: str,
                        qid: str, choice: int):
    from app.quizlets import deck as deckmod
    verdict = deckmod.grade(email, course_id, qid, choice, lesson_id=None)
    if verdict is None:
        await _tg("sendMessage", chat_id=chat_id,
                  text="That question expired (the deck refreshed). "
                       "Here is a fresh one:")
        await _send_quiz_question(chat_id, email, course_id)
        return
    # record the attempt so the mastery/performance loop sees Telegram play
    try:
        from app.schema.tenant_keys import tenant_stamp
        doc = {"offering_id": course_id, "qid": qid,
               "question": verdict.get("question", ""),
               "correct": bool(verdict.get("correct")),
               "source": "telegram",
               "ts": datetime.now(timezone.utc).isoformat()}
        doc.update(await tenant_stamp(email))
        await get_db()["quizlet_attempts"].insert_one(doc)
    except Exception:
        pass
    if verdict.get("correct"):
        text = "✅ Right. " + (verdict.get("why") or "")
    else:
        text = "❌ Not quite. " + (verdict.get("why") or "")
    kb = {"inline_keyboard": [[{"text": "Next question ▶️",
                                "callback_data": f"quiz:{course_id}"},
                               {"text": "Done", "callback_data": "menu"}]]}
    await _tg("sendMessage", chat_id=chat_id, text=text[:1000],
              reply_markup=kb)


# ── webhook ────────────────────────────────────────────────────────────

@router.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    secret = os.environ.get(WEBHOOK_SECRET_ENV, "")
    if not secret or request.headers.get(
            "x-telegram-bot-api-secret-token") != secret:
        raise HTTPException(403, "bad secret")
    update = await request.json()
    # Never let processing time make Telegram retry: handle async. Tasks
    # MUST be strongly referenced or the event loop may GC them mid-flight
    # (this silently ate the first real message).
    task = asyncio.get_running_loop().create_task(_handle(update))
    _TASKS.add(task)
    task.add_done_callback(_task_done)
    return {"ok": True}


_TASKS: set = set()


def _task_done(task) -> None:
    _TASKS.discard(task)
    exc = task.exception() if not task.cancelled() else None
    if exc:
        logger.error("[tg] update task failed: %r", exc)


async def _handle(update: dict):
    kind = "callback" if "callback_query" in update else "message"
    peek = ((update.get("message") or {}).get("text")
            or (update.get("callback_query") or {}).get("data") or "")[:60]
    logger.info("[tg] handling %s update %s: %r", kind,
                update.get("update_id"), peek)
    try:
        if "callback_query" in update:
            await _handle_callback(update["callback_query"])
        elif "message" in update:
            await _handle_message(update["message"])
    except Exception as e:
        logger.warning("[tg] update handling failed: %s", e)


BOT_USERNAME = "ApostlesLearning_bot"


async def _handle_group_message(msg: dict):
    """The linked discussion group: public conversation under channel posts.
    PERSONAL DATA NEVER APPEARS HERE — concierge/public mode only; anything
    personal redirects to the DM."""
    chat_id = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    text = (msg.get("text") or "").strip()

    # a channel post just landed in the discussion group — seed the thread
    if msg.get("is_automatic_forward"):
        await _tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
                  text="💬 Thoughts? Ask me anything about this passage.")
        return

    if not text:
        return
    mentioned = f"@{BOT_USERNAME}".lower() in text.lower()
    reply_to_bot = ((msg.get("reply_to_message") or {}).get("from") or {}) \
        .get("username") == BOT_USERNAME
    if not (mentioned or reply_to_bot):
        return                        # stay quiet unless addressed
    if text.startswith("/link"):
        await _tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
                  text=f"Linking is private — DM me: t.me/{BOT_USERNAME}")
        return
    clean = text.replace(f"@{BOT_USERNAME}", "").strip() or "Hi"
    await _typing(chat_id)
    reply = await _concierge(chat_id, clean)
    await _tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
              text=reply[:3900])


async def _handle_message(msg: dict):
    chat = msg.get("chat") or {}
    if chat.get("type") in ("group", "supergroup"):
        await _handle_group_message(msg)
        return
    if chat.get("type") != "private":
        return                       # bare channel posts are never chatted at
    chat_id = chat["id"]
    user_id = (msg.get("from") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not text:
        await _tg("sendMessage", chat_id=chat_id,
                  text="I can only read text messages for now 🙂 Type your "
                       "question, or /start for the menu.")
        return
    email = await _linked_email(user_id)

    if text.startswith("/start"):
        # deep-link payload from the web app's Connect Telegram button:
        # t.me/<bot>?start=link_<CODE> arrives as "/start link_<CODE>"
        payload = text.split(maxsplit=1)[1].strip() if " " in text else ""
        if payload.startswith("link_") and not email:
            linked = await _try_link(user_id, payload[5:])
            if linked:
                await _tg("sendMessage", chat_id=chat_id,
                          text="Linked ✅ This is your private study space "
                               "now — your courses, readings, quizzes, and "
                               "coach, just for you.",
                          reply_markup=_menu(True))
                return
        if email:
            await _tg("sendMessage", chat_id=chat_id,
                      text="Welcome back 👋 What shall we work on?",
                      reply_markup=_menu(True))
        else:
            await _tg("sendMessage", chat_id=chat_id,
                      text="Hi! 👋 I am Apostles, a study companion for "
                           "Christian higher education. Ask me anything, or "
                           "if you already use Apostles on the web, link "
                           "your account with /link CODE.",
                      reply_markup=_menu(False))
        return
    if text.startswith("/link"):
        code = text.replace("/link", "", 1).strip()
        if not code:
            await _tg("sendMessage", chat_id=chat_id,
                      text="Send /link followed by the code from the web "
                           "app, like: /link A1B2C3")
            return
        linked = await _try_link(user_id, code)
        if linked:
            await _tg("sendMessage", chat_id=chat_id,
                      text="Linked ✅ This chat now knows your courses.",
                      reply_markup=_menu(True))
        else:
            await _tg("sendMessage", chat_id=chat_id,
                      text="That code did not work (they expire after 30 "
                           "minutes). Mint a fresh one in the web app.")
        return
    if text.startswith("/help"):
        await _tg("sendMessage", chat_id=chat_id,
                  text="Ask me anything about Apostles. Linked students "
                       "can browse courses, read materials, and take "
                       "quizzes right here.",
                  reply_markup=_menu(bool(email)))
        return

    await _typing(chat_id)
    if email:
        # frame the question with the chat's active course context, if any
        try:
            sess = await get_db()["channel_sessions"].find_one(
                {"platform": "telegram", "platform_user_id": str(user_id)})
            title = (sess or {}).get("active_course_title")
            if title:
                text = f"[Regarding my course {title}] {text}"
        except Exception:
            pass
        reply = await _coach(email, text)
        await _tg("sendMessage", chat_id=chat_id, text=reply,
                  reply_markup={"inline_keyboard":
                                [[{"text": "📚 Courses", "callback_data": "courses"},
                                  {"text": "🃏 Quiz", "callback_data": "quizmenu"}]]})
    else:
        reply = await _concierge(chat_id, text)
        await _tg("sendMessage", chat_id=chat_id, text=reply)


async def _handle_callback(cq: dict):
    data = cq.get("data") or ""
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    user_id = (cq.get("from") or {}).get("id")
    await _tg("answerCallbackQuery", callback_query_id=cq.get("id"))
    if chat_id is None:
        return
    email = await _linked_email(user_id)

    if data == "whichschool":
        await _tg("sendMessage", chat_id=chat_id,
                  text="Tell me your school's name and I will find your "
                       "sign-in link.")
        return
    if data == "menu":
        await _tg("sendMessage", chat_id=chat_id, text="What next?",
                  reply_markup=_menu(bool(email)))
        return
    if not email:
        await _tg("sendMessage", chat_id=chat_id,
                  text="Link your account first: mint a code in the web "
                       "app, then send /link CODE here.")
        return

    if data == "courses":
        rows = [[{"text": t, "callback_data": f"course:{cid}"}]
                for cid, t in _courses(email)]
        await _tg("sendMessage", chat_id=chat_id, text="📚 Your courses:",
                  reply_markup={"inline_keyboard": rows})
    elif data.startswith("course:"):
        cid = data.split(":", 1)[1]
        # entering a course = this chat's active context ("room" feel):
        # subsequent questions are framed against this course
        try:
            title = dict(_courses(email)).get(cid, "")
            await get_db()["channel_sessions"].update_one(
                {"platform": "telegram", "platform_user_id": str(user_id)},
                {"$set": {"active_course": cid, "active_course_title": title,
                          "updated": datetime.now(timezone.utc).isoformat()}},
                upsert=True)
        except Exception:
            pass
        readings = _readings(email, cid)
        if not readings:
            await _tg("sendMessage", chat_id=chat_id,
                      text="No downloadable readings in that course yet.")
            return
        rows = [[{"text": ("📄 " + n)[:60], "callback_data": f"read:{m}"}]
                for m, n in readings[:12]]
        rows.append([{"text": "◀️ Back", "callback_data": "courses"}])
        await _tg("sendMessage", chat_id=chat_id, text="Readings:",
                  reply_markup={"inline_keyboard": rows})
    elif data.startswith("read:"):
        mongo_id = data.split(":", 1)[1]
        await _typing(chat_id)
        got = await asyncio.to_thread(_fetch_material, mongo_id)
        if not got:
            await _tg("sendMessage", chat_id=chat_id,
                      text="I could not fetch that document.")
            return
        name, blob = got
        await _tg_doc(chat_id, name, blob,
                      "📖 Tap to read. Ask me anything about it.")
    elif data == "quizmenu":
        await _send_quiz_menu(chat_id, email)
    elif data.startswith("quiz:"):
        await _send_quiz_question(chat_id, email, data.split(":", 1)[1])
    elif data.startswith("ans:"):
        _, cid, qid, idx = data.split(":", 3)
        await _grade_answer(chat_id, email, cid, qid, int(idx))
