"""Operator notifications — email Travis when a student logs in.

Fail-soft by design: if SMTP isn't configured the event is logged and the
login proceeds untouched — a notification must never break or slow a
student's login (it always runs as a background task).

Config (env):
  NOTIFY_SMTP_HOST  e.g. smtp.gmail.com
  NOTIFY_SMTP_PORT  default 587 (STARTTLS)
  NOTIFY_SMTP_USER  the sending account
  NOTIFY_SMTP_PASS  its app password
  NOTIFY_FROM       defaults to NOTIFY_SMTP_USER
  NOTIFY_TO         default travis.dayton@realtimedata.ai
"""
from __future__ import annotations

import asyncio
import logging
import os
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage

logger = logging.getLogger(__name__)

NOTIFY_TO = os.environ.get("NOTIFY_TO", "travis.dayton@realtimedata.ai")


def _send_telegram_sync(subject: str, body: str) -> bool:
    """Operator alert via the Apostles bot — instant, no SMTP needed."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("NOTIFY_TELEGRAM_CHAT", "8271400715")
    if not token:
        return False
    try:
        import httpx
        httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                   json={"chat_id": chat, "text": f"{subject}\n{body}"[:4000]},
                   timeout=15)
        return True
    except Exception as e:
        logger.warning("[notify] telegram send failed: %s", e)
        return False


def _send_sync(subject: str, body: str) -> None:
    if _send_telegram_sync(subject, body):
        return
    host = os.environ.get("NOTIFY_SMTP_HOST", "")
    user = os.environ.get("NOTIFY_SMTP_USER", "")
    pwd = os.environ.get("NOTIFY_SMTP_PASS", "")
    if not (host and user and pwd):
        logger.info("[notify] SMTP not configured — would have sent: %s", subject)
        return
    port = int(os.environ.get("NOTIFY_SMTP_PORT", "587"))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("NOTIFY_FROM", user)
    msg["To"] = NOTIFY_TO
    msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=20) as s:
        s.starttls()
        s.login(user, pwd)
        s.send_message(msg)
    logger.info("[notify] sent: %s", subject)


async def notify_login(student_email: str, domain: str, *, via: str = "portal") -> None:
    """Background task on every successful login. Never raises."""
    try:
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        subject = f"Apostles login: {student_email}"
        body = (f"Student login on Apostles\n\n"
                f"  who:    {student_email}\n"
                f"  campus: {domain}\n"
                f"  via:    {via}\n"
                f"  when:   {when}\n")
        await asyncio.to_thread(_send_sync, subject, body)
    except Exception as e:
        logger.warning("[notify] login notification failed (login unaffected): %s", e)


async def notify_login_failure(username: str, domain: str, detail: str) -> None:
    """Background task on a FAILED portal login — a broken first trial must
    be loud. Never raises; never includes the password."""
    try:
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        subject = "⚠️ Apostles login FAILED"
        body = (f"  who:    {username}@{domain}\n"
                f"  detail: {detail[:200]}\n"
                f"  when:   {when}\n"
                f"If this is a new school, check the login graph handles it.")
        await asyncio.to_thread(_send_sync, subject, body)
    except Exception as e:
        logger.warning("[notify] failure notification failed: %s", e)
