"""Student writing-voice layer for the homework paper agent.

Learns HOW a student writes — from their uploaded prior papers and their
in-platform writing — and exposes it as (a) a synthesized style descriptor and
(b) a retrievable corpus of the student's own sentences, so generation can be
conditioned on the student's real register.

HARD coupling rule (see VOICE_DESIGN.md): voice is a SOFT objective that shapes
*how* prose reads; it never relaxes grounding, adds facts, or weakens the
citation floor.  Cold-start (no samples) -> no fabricated voice: callers get
has_voice=False and must fall back to neutral-but-grounded generation.

Storage is additive only: (:VoiceSample) nodes hung off the Student root in the
per-student FalkorDB graph, plus Student.voice_profile_json.  Retrieval mirrors
app.homework.retrieval — load candidates, rank by Python cosine against the same
Voyage 2048d space the coursework uses.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import statistics
import uuid
from datetime import datetime, timezone

from app.api.lms import _cosine
from app.falkordb_helpers import rows_to_dicts
from app.graph.embedder import embed_text
from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

MIN_SAMPLE_CHARS = 220      # below this, too little signal ("make it shorter")
MAX_SAMPLES = 500           # cap the per-student corpus; prune oldest beyond this
MAX_PROFILE_CHARS = 2600    # representative concat fed to descriptor synthesis
EXEMPLAR_K = 6              # own-sentences retrieved per draft topic


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


def _clean(text: str) -> str:
    return " ".join((text or "").split()).strip()


async def _embed(text: str, *, input_type: str) -> list[float]:
    return await asyncio.to_thread(embed_text, text, input_type=input_type)


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

async def add_sample(email: str, text: str, source: str) -> str | None:
    """Persist one student-authored writing sample (length + dedup filtered).

    `source` in {'upload','chat','edit'}.  Returns the sample_id, or None when
    the text is too short or already stored.  Never raises — capture must never
    break the calling turn.
    """
    text = _clean(text)
    if len(text) < MIN_SAMPLE_CHARS:
        return None
    th = _hash(text)
    try:
        graph = get_student_graph(email)
        existing = rows_to_dicts(graph.query(
            "MATCH (s:Student {email:$e})-[:HAS_VOICE_SAMPLE]->"
            "(v:VoiceSample {text_hash:$h}) RETURN v.sample_id AS sid LIMIT 1",
            {"e": email, "h": th}))
        if existing:
            return None
        emb = await _embed(text, input_type="document")
        sid = f"vs-{uuid.uuid4().hex[:12]}"
        graph.query(
            "MATCH (s:Student {email:$e}) "
            "CREATE (s)-[:HAS_VOICE_SAMPLE]->(v:VoiceSample {"
            "  sample_id:$sid, student_email:$e, text:$text, text_hash:$h, "
            "  source:$src, char_len:$n, embedding:$emb, created_at:$now})",
            {"e": email, "sid": sid, "text": text, "h": th, "src": source,
             "n": len(text), "emb": emb, "now": _now()})
        await asyncio.to_thread(_prune, email)
        return sid
    except Exception as e:
        logger.warning("voice.add_sample failed for %s: %s", email, e)
        return None


def _segment(text: str) -> list[str]:
    """Split a whole document (an uploaded paper) into paragraph-sized samples."""
    out = []
    for p in re.split(r"\n\s*\n+", text or ""):
        p = _clean(p)
        if len(p) >= MIN_SAMPLE_CHARS:
            out.append(p)
    return out


async def add_document(email: str, text: str, source: str = "upload") -> int:
    """Segment a whole document into samples and store each. Returns count stored."""
    n = 0
    for seg in _segment(text):
        if await add_sample(email, seg, source):
            n += 1
    return n


REBUILD_EVERY = 6   # rebuild the descriptor once this many new samples accrue


async def _count_samples(email: str) -> int:
    try:
        graph = get_student_graph(email)
        rows = rows_to_dicts(graph.query(
            "MATCH (s:Student {email:$e})-[:HAS_VOICE_SAMPLE]->(v:VoiceSample) "
            "RETURN count(v) AS n", {"e": email}))
        return int(rows[0]["n"]) if rows else 0
    except Exception:
        return 0


async def capture(email: str, text: str, source: str) -> None:
    """Background-friendly capture: store the student's prose, and rebuild the
    descriptor only when there's none yet or enough new samples have accrued
    (exemplar retrieval stays fresh without a rebuild).  Never raises."""
    try:
        stored = await add_document(email, text, source)
        if not stored:
            return
        prof = _load_profile(email)
        total = await _count_samples(email)
        if prof is None or (total - int(prof.get("n_samples", 0))) >= REBUILD_EVERY:
            await build_profile(email, force=True)
    except Exception as e:
        logger.warning("voice.capture failed for %s: %s", email, e)


def extract_text(filename: str, data: bytes) -> str:
    """Best-effort text extraction from an uploaded .txt/.md/.docx/.pdf."""
    name = (filename or "").lower()
    try:
        if name.endswith((".txt", ".md")):
            return data.decode("utf-8", errors="ignore")
        if name.endswith(".docx"):
            import io
            from docx import Document
            d = Document(io.BytesIO(data))
            return "\n\n".join(p.text for p in d.paragraphs if (p.text or "").strip())
        if name.endswith(".pdf"):
            import io
            from pypdf import PdfReader
            r = PdfReader(io.BytesIO(data))
            return "\n\n".join((pg.extract_text() or "") for pg in r.pages)
    except Exception as e:
        logger.warning("voice.extract_text failed for %s: %s", filename, e)
    return ""


async def voice_status(email: str) -> dict:
    prof = _load_profile(email)
    return {
        "has_voice": bool(prof and prof.get("descriptor")),
        "n_samples": await _count_samples(email),
        "built_at": (prof or {}).get("built_at"),
    }


def _prune(email: str) -> None:
    """Keep only the most-recent MAX_SAMPLES samples.  Deletes ONLY our own
    additive VoiceSample nodes — never touches coursework or documents."""
    try:
        graph = get_student_graph(email)
        rows = rows_to_dicts(graph.query(
            "MATCH (s:Student {email:$e})-[:HAS_VOICE_SAMPLE]->(v:VoiceSample) "
            "RETURN v.sample_id AS sid ORDER BY v.created_at DESC", {"e": email}))
        stale = [r["sid"] for r in rows[MAX_SAMPLES:]]
        if stale:
            graph.query(
                "MATCH (s:Student {email:$e})-[:HAS_VOICE_SAMPLE]->(v:VoiceSample) "
                "WHERE v.sample_id IN $ids DETACH DELETE v",
                {"e": email, "ids": stale})
    except Exception as e:
        logger.warning("voice._prune failed for %s: %s", email, e)


# ---------------------------------------------------------------------------
# Deterministic style features
# ---------------------------------------------------------------------------

_WORD = re.compile(r"[A-Za-z']+")
_SENT = re.compile(r"[.!?]+\s+")
_FIRST_PERSON = {"i", "we", "my", "our", "me", "us"}


def _features(texts: list[str]) -> dict:
    blob = "\n\n".join(texts)
    words = _WORD.findall(blob.lower())
    nwords = max(1, len(words))
    sents = [s for s in _SENT.split(blob) if s.strip()]
    sent_lens = [len(_WORD.findall(s)) for s in sents] or [0]

    def per_1k(c: int) -> float:
        return round(1000.0 * c / nwords, 2)

    return {
        "n_words": len(words),
        "sent_len_mean": round(statistics.mean(sent_lens), 1),
        "sent_len_sd": round(statistics.pstdev(sent_lens), 1) if len(sent_lens) > 1 else 0.0,
        "type_token_ratio": round(len(set(words)) / nwords, 3),
        "mean_word_len": round(sum(len(w) for w in words) / nwords, 2),
        "comma_per_1k": per_1k(blob.count(",")),
        "semicolon_per_1k": per_1k(blob.count(";")),
        "emdash_per_1k": per_1k(blob.count("—") + blob.count("--")),
        "question_per_1k": per_1k(blob.count("?")),
        "first_person_per_1k": per_1k(sum(1 for w in words if w in _FIRST_PERSON)),
    }


# ---------------------------------------------------------------------------
# Profile build (idempotent — keyed by sample content hash)
# ---------------------------------------------------------------------------

async def _load_samples(email: str) -> list[dict]:
    try:
        graph = get_student_graph(email)
        return rows_to_dicts(graph.query(
            "MATCH (s:Student {email:$e})-[:HAS_VOICE_SAMPLE]->(v:VoiceSample) "
            "RETURN v.text AS text, v.embedding AS embedding, "
            "       v.created_at AS created_at "
            "ORDER BY v.created_at DESC", {"e": email}))
    except Exception as e:
        logger.warning("voice._load_samples failed for %s: %s", email, e)
        return []


def _representative(texts: list[str], limit: int = MAX_PROFILE_CHARS) -> str:
    """A diverse, capped concatenation (newest-first) for descriptor synthesis."""
    out, used = [], 0
    for t in texts:
        if used >= limit:
            break
        if used + len(t) > limit:
            t = t[: max(0, limit - used)]
        out.append(t)
        used += len(t)
    return "\n\n---\n\n".join(out)


async def build_profile(email: str, *, force: bool = False) -> dict | None:
    """(Re)build the student's voice profile. Returns None on cold start (no
    samples) — callers must NOT fabricate a voice."""
    samples = await _load_samples(email)
    texts = [s["text"] for s in samples if s.get("text")]
    if not texts:
        return None
    sample_hash = _hash("|".join(sorted(_hash(t) for t in texts)))
    cached = _load_profile(email)
    if cached and cached.get("sample_hash") == sample_hash and not force:
        return cached
    feats = _features(texts)
    descriptor = await _synthesize_descriptor(texts, feats)
    profile = {
        "built_at": _now(),
        "sample_hash": sample_hash,
        "n_samples": len(texts),
        "n_chars": sum(len(t) for t in texts),
        "features": feats,
        "descriptor": descriptor,
    }
    _save_profile(email, profile)
    return profile


def _load_profile(email: str) -> dict | None:
    try:
        graph = get_student_graph(email)
        rows = rows_to_dicts(graph.query(
            "MATCH (s:Student {email:$e}) RETURN s.voice_profile_json AS p",
            {"e": email}))
        if rows and rows[0].get("p"):
            return json.loads(rows[0]["p"])
    except Exception as e:
        logger.warning("voice._load_profile failed for %s: %s", email, e)
    return None


def _save_profile(email: str, profile: dict) -> None:
    try:
        graph = get_student_graph(email)
        graph.query("MATCH (s:Student {email:$e}) SET s.voice_profile_json = $p",
                    {"e": email, "p": json.dumps(profile)})
    except Exception as e:
        logger.warning("voice._save_profile failed for %s: %s", email, e)


async def _synthesize_descriptor(texts: list[str], feats: dict) -> str:
    sample = _representative(texts)
    system = (
        "/no_think\nYou analyze a student's authentic writing and describe their "
        "VOICE — how they write, not what they write about — so another writer "
        "could match it. Cover: sentence rhythm and length variety, vocabulary "
        "level and favorite constructions, formality, how they open and connect "
        "ideas, punctuation habits, and overall tone. Be concrete and specific to "
        "THIS writer. One tight paragraph, no preamble. Describe only style; never "
        "repeat their topics or claims.\n"
        'Output ONLY JSON: {"descriptor": "<one paragraph>"}.')
    user = (f"Measured features: {json.dumps(feats)}\n\n"
            f"Writing samples:\n{sample}\n\nReturn ONLY the JSON.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=320, temperature=0.3)
        d = (b or {}).get("descriptor")
        if isinstance(d, str) and d.strip():
            return d.strip()
    except QwenError as e:
        logger.warning("voice descriptor synth failed: %s", e)
    return ""


# ---------------------------------------------------------------------------
# Inject (style-RAG) — the payload generation conditions on
# ---------------------------------------------------------------------------

async def voice_context(email: str, topic: str, *, k: int = EXEMPLAR_K) -> dict:
    """Inject payload: the student's style descriptor + their most topic-relevant
    own sentences.  has_voice=False ⇒ cold start; caller falls back to neutral
    generation and must NOT fabricate a voice."""
    profile = _load_profile(email)
    if not profile or not profile.get("descriptor"):
        return {"has_voice": False, "descriptor": "", "exemplars": [], "features": {}}
    exemplars: list[str] = []
    try:
        cand = [s for s in await _load_samples(email)
                if s.get("embedding") and s.get("text")]
        if cand and topic:
            qvec = await _embed(topic, input_type="query")
            qdim = len(qvec)
            cand = [c for c in cand if len(c.get("embedding") or []) == qdim]
            scored = sorted(
                ({"text": c["text"], "score": _cosine(qvec, c["embedding"])}
                 for c in cand),
                key=lambda x: x["score"], reverse=True)
            exemplars = [s["text"] for s in scored[:k]]
        elif cand:
            exemplars = [c["text"] for c in cand[:k]]
    except Exception as e:
        logger.warning("voice_context retrieval failed for %s: %s", email, e)
    return {"has_voice": True, "descriptor": profile["descriptor"],
            "exemplars": exemplars, "features": profile.get("features", {})}


def render_voice_block(vc: dict, *, max_exemplars: int = 4, max_chars: int = 320) -> str:
    """Prompt fragment for a draft system prompt.  Empty string on cold start so
    generation is byte-for-byte unchanged when there's no voice."""
    if not vc or not vc.get("has_voice") or not vc.get("descriptor"):
        return ""
    ex = [f'  • "{_clean(t)[:max_chars]}"'
          for t in (vc.get("exemplars") or [])[:max_exemplars]]
    ex_block = ("\nExamples of how THIS student writes (match the register and "
                "rhythm, NOT the content):\n" + "\n".join(ex)) if ex else ""
    return (
        "\n\nSTUDENT VOICE — write so it sounds like the student wrote it:\n"
        f"{vc['descriptor']}\n"
        f"{ex_block}\n"
        "Voice shapes HOW you write, never WHAT is true: do not add, soften, or "
        "invent any fact or citation to fit the voice. Grounding and citation "
        "rules above override this block."
    )
