"""Concept-diagram service — turn any grounded explanation into a C4-style diagram.

Parameterised + reusable: the Coach and the document reader both call
``concept_diagram(text, title)``. Qwen emits only the C4-PlantUML *elements* (we own
the ``@startuml``/``!include``/``title``/``@enduml`` boilerplate, so the LLM can't
break the wrapper); we render via Kroki, validate, retry once on a syntax error, and
fail OPEN (no diagram) so a bad model output never breaks the explanation.

The diagram re-represents ALREADY-grounded text (a faithfulness-gated answer), so it
introduces no new claims. Results are cached by content hash (Mongo coach_diagrams);
identical explanations reuse the render. Output is a self-contained SVG data-URI the
frontend drops into an <img> (sandboxed — no script execution).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re

import httpx

from app.config import settings
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_CACHE = "coach_diagrams"
_HEADER = "@startuml\n!include <C4/C4_Container>\nLAYOUT_TOP_DOWN()\nHIDE_STEREOTYPE()\n"

_SYSTEM = (
    "You convert a grounded explanation into a C4-PlantUML diagram that models the "
    "CONCEPT structurally, so a student can see its parts and how they relate.\n\n"
    "Output ONLY a JSON object: {\"puml\": \"<C4 element lines>\"}.\n"
    "The puml value is ELEMENT LINES ONLY — do NOT include @startuml, @enduml, "
    "!include, title, or code fences; those are added for you.\n"
    "Use ONLY these C4 macros:\n"
    "  Person(id,\"name\",\"desc\")\n"
    "  System_Boundary(id,\"label\"){ ...containers... }\n"
    "  Container(id,\"name\",\"tag\",\"desc\")   ContainerDb(id,\"name\",\"tag\",\"desc\")\n"
    "  Rel(a,b,\"label\")   Rel_U/Rel_D/Rel_L/Rel_R(a,b,\"label\")\n"
    "Rules:\n"
    "- Model the concept in the explanation: its key elements/aspects become "
    "Containers, grouped inside one or two System_Boundary blocks, connected by Rel "
    "to show how they relate or flow.\n"
    "- If the explanation contrasts two views/traditions, make TWO System_Boundary "
    "blocks and a Rel between the diverging parts.\n"
    "- ids: short, lowercase, [a-z0-9_], unique. names <= 4 words; descriptions <= 8 "
    "words; NO line breaks inside any label. 4 to 10 containers total.\n"
    "- Ground STRICTLY in the explanation — never invent entities or claims.\n"
    "- Diagram ONLY the traditions/views the explanation actually discusses. If it "
    "covers a single tradition, draw ONE System_Boundary; never add a tradition the "
    "explanation does not mention (the explanation already reflects the reader's "
    "chosen sources).\n"
    "Return ONLY the JSON object."
)


def _key(text: str, style: str = "c4") -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    return hashlib.sha256(f"{style}|{norm}".encode("utf-8")).hexdigest()


def _db():
    from app.mongo_driver import get_db
    return get_db()


def _sanitize_body(body: str) -> str:
    """Keep only element lines; drop any boilerplate/fences the model added."""
    out = []
    for ln in (body or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("```"):
            continue
        if re.match(r"^(@startuml|@enduml|!include|LAYOUT_|title\b|@start|@end)", s, re.I):
            continue
        out.append(ln.rstrip())
    return "\n".join(out).strip()


def _wrap(title: str, body: str) -> str:
    t = re.sub(r"\s+", " ", (title or "Concept")).strip()[:80] or "Concept"
    return f"{_HEADER}title {t}\n{body}\n@enduml"


async def _gen_body(title: str, text: str, fix_error: str | None = None) -> str:
    user = (f"Concept title: {title}\n\n"
            f"Explanation to model (ground the diagram ONLY in this):\n{text[:4000]}\n")
    if fix_error:
        user += (f"\nYour previous diagram FAILED to render with this error:\n{fix_error}\n"
                 "Fix the C4-PlantUML syntax (balance braces, quote every label, valid "
                 "unique ids, one macro per line). Return ONLY the JSON object.")
    try:
        bundle = await chat_json(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": user}],
            max_tokens=900, temperature=0.2)
    except QwenError as e:
        logger.warning("[diagram] qwen unavailable: %s", e)
        return ""
    return _sanitize_body((bundle.get("puml") if isinstance(bundle, dict) else "") or "")


async def _render_kroki(puml: str) -> tuple[bool, str]:
    """(ok, svg) on success; (False, error_text) otherwise. Never raises."""
    url = settings.kroki_url.rstrip("/") + "/plantuml/svg"
    try:
        async with httpx.AsyncClient(timeout=40) as c:
            r = await c.post(url, content=puml.encode("utf-8"))
    except Exception as e:
        return False, f"render transport error: {e}"
    ctype = r.headers.get("content-type", "")
    if r.status_code == 200 and ctype.startswith("image/svg"):
        return True, r.text
    return False, (r.text or "")[:300]


async def concept_diagram(text: str, title: str = "Concept") -> dict:
    """Return {ok, data_uri, cached} for a C4 diagram of the explanation. Fails OPEN
    ({ok: False}) — a diagram is never allowed to break an explanation."""
    if not settings.diagrams_enabled:
        return {"ok": False, "disabled": True}
    text = (text or "").strip()
    if len(text) < 40:                       # too little to model meaningfully
        return {"ok": False}

    key = _key(text)
    try:
        hit = await _db()[_CACHE].find_one({"_id": key})
    except Exception:
        hit = None
    if hit and hit.get("payload", {}).get("ok"):
        return {**hit["payload"], "cached": True}

    body = await _gen_body(title, text)
    if not body:
        return {"ok": False}
    ok, out = await _render_kroki(_wrap(title, body))
    if not ok:                                # one repair pass with the error
        body = await _gen_body(title, text, fix_error=out)
        if body:
            ok, out = await _render_kroki(_wrap(title, body))
    if not ok:
        logger.warning("[diagram] render failed after retry: %s", out[:140])
        return {"ok": False}

    data_uri = "data:image/svg+xml;base64," + base64.b64encode(out.encode("utf-8")).decode()
    payload = {"ok": True, "data_uri": data_uri}
    try:
        from datetime import datetime, timezone
        await _db()[_CACHE].update_one(
            {"_id": key}, {"$set": {"payload": payload, "title": title[:120],
                                    "at": datetime.now(timezone.utc)},
                           "$inc": {"stores": 1}}, upsert=True)
    except Exception as e:
        logger.warning("[diagram] cache put failed: %s", e)
    return {**payload, "cached": False}
