"""Gmail action endpoints — read full messages, stream attachments, send replies."""

import base64
import logging
import re
from email.mime.text import MIMEText

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.store import get_student_by_email
from app.sync.run import _ensure_fresh_token
from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)
router = APIRouter()

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"


class ReplyRequest(BaseModel):
    gmail_id: str
    body: str
    cc: str | None = None


@router.get("/email/{gmail_id}")
async def get_email(gmail_id: str, request: Request):
    """Fetch full email body via Gmail API."""
    email = get_session_email(request)
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(401, "Student not found")
    token = await _ensure_fresh_token(student)

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{GMAIL_API}/messages/{gmail_id}",
            params={"format": "full"},
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code != 200:
            raise HTTPException(resp.status_code, f"Gmail API: {resp.text[:200]}")
        msg = resp.json()

    # Extract headers
    headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}

    # Extract body — walk MIME parts
    body_text = _extract_body(msg.get("payload", {}))

    # Extract attachments
    attachments = _extract_attachments(msg.get("payload", {}))

    resource_links = _extract_resource_links(body_text)

    return {
        "id": gmail_id,
        "subject": headers.get("Subject", ""),
        "from": headers.get("From", ""),
        "to": headers.get("To", ""),
        "cc": headers.get("Cc", ""),
        "date": headers.get("Date", ""),
        "message_id": headers.get("Message-ID", ""),
        "body_text": body_text,
        "snippet": msg.get("snippet", ""),
        "attachments": attachments,
        "resource_links": resource_links,
        "thread_id": msg.get("threadId"),
    }


@router.get("/email/{gmail_id}/attachment/{attachment_id}")
async def get_attachment(gmail_id: str, attachment_id: str, request: Request,
                         filename: str = "attachment"):
    """Stream a Gmail attachment directly to the browser."""
    email = get_session_email(request)
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(401, "Student not found")
    token = await _ensure_fresh_token(student)

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{GMAIL_API}/messages/{gmail_id}/attachments/{attachment_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code != 200:
            raise HTTPException(resp.status_code, "Could not fetch attachment")
        data = resp.json().get("data", "")

    file_bytes = base64.urlsafe_b64decode(data + "==")

    # Guess content type from filename extension
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime_map = {
        "pdf": "application/pdf", "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xls": "application/vnd.ms-excel",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "zip": "application/zip",
    }
    content_type = mime_map.get(ext, "application/octet-stream")

    # PDFs open inline; everything else downloads
    disposition = "inline" if ext == "pdf" else f'attachment; filename="{filename}"'

    return StreamingResponse(
        iter([file_bytes]),
        media_type=content_type,
        headers={"Content-Disposition": disposition},
    )


@router.post("/email/reply")
async def send_reply(request: Request, body: ReplyRequest):
    """Send a reply to an email via Gmail API."""
    email = get_session_email(request)
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(401, "Student not found")
    token = await _ensure_fresh_token(student)

    # Get the original message to extract reply headers
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{GMAIL_API}/messages/{body.gmail_id}",
            params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Message-ID", "References"]},
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code != 200:
            raise HTTPException(resp.status_code, f"Cannot fetch original: {resp.text[:200]}")
        original = resp.json()

    headers = {h["name"]: h["value"] for h in original.get("payload", {}).get("headers", [])}
    original_subject = headers.get("Subject", "")
    original_from = headers.get("From", "")
    original_msg_id = headers.get("Message-ID", "")
    original_refs = headers.get("References", "")
    thread_id = original.get("threadId")

    # Build reply
    reply_subject = original_subject if original_subject.startswith("Re:") else f"Re: {original_subject}"
    reply = MIMEText(body.body)
    reply["To"] = original_from
    reply["From"] = email
    reply["Subject"] = reply_subject
    if body.cc:
        reply["Cc"] = body.cc
    if original_msg_id:
        reply["In-Reply-To"] = original_msg_id
        reply["References"] = (original_refs + " " + original_msg_id).strip()

    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()

    # Send via Gmail API
    async with httpx.AsyncClient(timeout=15.0) as client:
        send_resp = await client.post(
            f"{GMAIL_API}/messages/send",
            json={"raw": raw, "threadId": thread_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        if send_resp.status_code != 200:
            raise HTTPException(send_resp.status_code, f"Send failed: {send_resp.text[:200]}")
        sent = send_resp.json()

    # Mark original as replied in Neo4j
    driver = get_neo4j()
    with driver.session() as session:
        session.run(
            """
            MATCH (e:EmailThread {gmail_id: $gid, student_email: $email})
            SET e.replied_at = datetime(), e.replied = true
            """,
            gid=body.gmail_id, email=email,
        )

    return {
        "ok": True,
        "sent_id": sent.get("id"),
        "thread_id": sent.get("threadId"),
    }


def _extract_body(payload: dict) -> str:
    """Walk MIME tree, return text body (preferring text/plain over text/html)."""
    if not payload:
        return ""

    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")

    if body_data and mime_type == "text/plain":
        return base64.urlsafe_b64decode(body_data + "==").decode("utf-8", errors="replace")

    # Walk parts
    parts = payload.get("parts", [])
    if parts:
        # Prefer text/plain
        for part in parts:
            if part.get("mimeType") == "text/plain":
                data = part.get("body", {}).get("data")
                if data:
                    return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
        # Fall back to text/html (stripped)
        for part in parts:
            if part.get("mimeType") == "text/html":
                data = part.get("body", {}).get("data")
                if data:
                    html = base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
                    return _strip_html(html)
        # Recurse into multipart
        for part in parts:
            if part.get("mimeType", "").startswith("multipart/"):
                result = _extract_body(part)
                if result:
                    return result

    if body_data:
        try:
            return base64.urlsafe_b64decode(body_data + "==").decode("utf-8", errors="replace")
        except Exception:
            return ""

    return ""


def _extract_attachments(payload: dict) -> list:
    """Find all attachment parts in a message."""
    attachments = []

    def walk(part):
        filename = part.get("filename", "")
        if filename:
            body = part.get("body", {})
            attachments.append({
                "filename": filename,
                "mime_type": part.get("mimeType", ""),
                "size": body.get("size", 0),
                "attachment_id": body.get("attachmentId"),
            })
        for child in part.get("parts", []):
            walk(child)

    walk(payload)
    return attachments


def _extract_resource_links(body_text: str) -> list[dict]:
    """Extract educational/administrative URLs from email body. Skip noise."""
    if not body_text:
        return []

    urls = re.findall(r'https?://[^\s<>"\')\]]+', body_text)

    noise = [
        "unsubscribe", "tracking", "click.", "open.", "email.", "mailchimp",
        "sendgrid", "googleusercontent", "fonts.google", "gstatic", ".gif",
        ".png", ".jpg", ".jpeg", "beacon", "pixel", "analytics", "utm_",
        "list-manage", "mailgun", "sparkpost",
    ]
    edu_admin = [
        "nyu.edu", "brightspace", "canvas", ".edu", "drive.google.com",
        "docs.google.com", "forms.google.com", "zoom.us", "webex",
        "calendly", "studentlink", "bursar", "financial", "registrar",
        "housing", "albert", "qualtrics", "docusign", "adobe.com/sign",
    ]

    seen = set()
    results = []
    for url in urls:
        url = url.rstrip(".,;)")
        if url in seen:
            continue
        seen.add(url)

        if any(n in url.lower() for n in noise):
            continue

        is_resource = any(e in url.lower() for e in edu_admin)
        if not is_resource:
            continue

        # Derive a short label from the domain/path
        label = _url_label(url)
        results.append({"url": url, "label": label})
        if len(results) >= 8:
            break

    return results



def _url_label(url: str) -> str:
    """Derive a human-readable label from a URL."""
    try:
        from urllib.parse import urlparse
        p = urlparse(url)
        host = p.netloc.replace("www.", "")
        path = p.path.rstrip("/")
        last = path.split("/")[-1] if path else ""
        last = last.replace("-", " ").replace("_", " ").title()
        return f"{last} ({host})" if last else host
    except Exception:
        return url[:60]


def _strip_html(html: str) -> str:
    """Convert HTML email to clean readable plain text."""
    # Remove non-content blocks entirely
    html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r"<!--.*?-->", "", html, flags=re.DOTALL)

    # Block elements → newlines
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    html = re.sub(r"</?(?:p|div|section|article|header|footer|h[1-6]|blockquote|pre|tr)[^>]*>",
                  "\n", html, flags=re.IGNORECASE)
    html = re.sub(r"<li[^>]*>", "\n• ", html, flags=re.IGNORECASE)
    html = re.sub(r"<hr[^>]*>", "\n---\n", html, flags=re.IGNORECASE)

    # Strip remaining tags
    html = re.sub(r"<[^>]+>", "", html)

    # Decode common HTML entities
    entities = {
        "&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">",
        "&quot;": '"', "&#39;": "'", "&apos;": "'", "&mdash;": "—",
        "&ndash;": "–", "&hellip;": "…", "&copy;": "©", "&reg;": "®",
        "&trade;": "™", "&laquo;": "«", "&raquo;": "»",
    }
    for ent, char in entities.items():
        html = html.replace(ent, char)
    # Numeric entities
    html = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), html)
    html = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), html)

    # Collapse excessive blank lines (max 2 consecutive)
    html = re.sub(r"\n{3,}", "\n\n", html)
    # Trim lines
    lines = [line.strip() for line in html.splitlines()]
    # Drop lines that are just whitespace or single characters (table artifacts)
    lines = [l for l in lines if len(l) > 1 or l in ("•", "—", "–")]
    return "\n".join(lines).strip()
