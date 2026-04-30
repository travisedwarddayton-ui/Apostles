"""LMS info + knowledge endpoints.

  - GET  /api/lms/info             → student's LMS platform shape
  - POST /api/lms/extract          → kick off the material-extractor sweep
  - GET  /api/lms/course/{id}/concepts → concept cloud + summaries for a course
  - POST /api/lms/assignment/{id}/chat → RAG-grounded chat against the
                                          assignment's chunks + concept-linked
                                          sibling materials
"""

import os

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.lms_config import lms_for_university
from app.neo4j_driver import get_neo4j

router = APIRouter()

JINA_EMBED_URL = os.environ.get("JINA_EMBED_URL", "http://172.17.0.1:8089/v1/embeddings")
JINA_EMBED_MODEL = os.environ.get("JINA_EMBED_MODEL", "jina-code-v2")


def _student_email(request: Request) -> str:
    return (
        request.headers.get("X-Student-Email")
        or get_session_email(request)
    )


@router.get("/lms/info")
async def lms_info(request: Request):
    """Return the LMS platform info for the current student.

    Reads the Student's university_domain from Neo4j and resolves it via the
    Python-side LMS_BY_UNIVERSITY table. Returns a stable shape the dashboard
    can render without conditionals.
    """
    email = get_session_email(request)
    driver = get_neo4j()
    with driver.session() as s:
        rec = s.run(
            "MATCH (st:Student {email: $email}) RETURN st.university_domain AS d",
            email=email,
        ).single()
    domain = rec["d"] if rec else None
    info = lms_for_university(domain)
    return {
        "type": info["type"],
        "domain": info["domain"],
        "url": info["url"],
        "label": info["label"],
        "apiBase": info["api_base"],
        "universityDomain": domain,
    }


@router.post("/lms/extract")
async def trigger_extract(request: Request, background: BackgroundTasks,
                          limit: int = 30, course_lms_id: str | None = None):
    """Kick off the material-extractor sweep for the current student.

    Runs in the background — fetch, parse, chunk, embed (Jina), and run
    Qwen 3.6 27B for summary/concepts/prerequisites.  Idempotent: only
    untouched :LMSResource rows are processed.
    """
    from app.sync.material_extractor import run_sweep

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    async def _run():
        try:
            from app.config import settings
            await run_sweep(
                student_email=email,
                course_lms_id=course_lms_id,
                limit=limit,
                concurrency=2,
                fastapi_url="http://localhost:8000",
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).exception("material_extractor sweep failed: %s", e)

    background.add_task(_run)
    return {"ok": True, "scheduled_for": email, "limit": limit, "course_lms_id": course_lms_id}


@router.post("/lms/assignment/{lms_id}/process")
async def process_assignment(lms_id: str, request: Request):
    """Synchronously process a single assignment.  Fetches the Canvas
    assignment page with cookies, parses it, runs Qwen, writes concepts
    + summary to the LMSAssignment node.  Returns when done (~30s)."""
    from app.sync.material_extractor import process_one_assignment
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return await process_one_assignment(
        student_email=email, lms_id=lms_id,
        fastapi_url="http://localhost:8000",
    )


@router.post("/lms/auto-schedule")
async def trigger_auto_schedule(request: Request, background: BackgroundTasks,
                                lookahead_days: int = 30):
    """Run the semantic-study-calendar auto-populator for the current student.

    Reads :LMSAssignment + their MENTIONS-linked :LMSConcepts, scores each
    by importance (points, due-date proximity, concept centrality), groups
    overlapping concepts into clusters, and writes :StudyBlock nodes the
    calendar week view renders.  Idempotent — wipes auto-generated blocks
    first, manual blocks survive.
    """
    from app.sync.study_scheduler import auto_populate

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    # Run inline rather than background — the scheduler is fast (<1s for
    # ~100 assignments) and the student deserves an immediate "30 blocks
    # created" toast.
    result = auto_populate(email, lookahead_days=lookahead_days)
    return {"ok": True, **result}


@router.get("/lms/assignment/{lms_id}/insights")
async def assignment_insights(lms_id: str, request: Request):
    """Per-assignment enriched view: Qwen-extracted summary + concepts +
    prerequisites + objectives, plus the same insights for every linked
    resource so the dashboard can render a single "study this" panel.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        asg = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})
            RETURN a.lms_id AS lms_id, a.title AS title, a.html_url AS html_url,
                   a.points AS points, a.due_date AS due_date,
                   a.description AS description,
                   a.summary AS summary, a.material_kind AS kind,
                   a.prerequisites AS prerequisites,
                   a.learning_objectives AS objectives,
                   a.processed_at AS processed_at,
                   a.synthesized AS synthesized,
                   a.completed_at AS completed_at,
                   coalesce(a.notepad_text, '') AS notepad_text,
                   coalesce(a.objectives_done, []) AS objectives_done,
                   a.submission_score AS submission_score,
                   a.submission_workflow AS submission_workflow
            """,
            email=email, lid=lms_id,
        ).single()
        if not asg:
            raise HTTPException(404, "Assignment not found")

        concepts = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})-[:MENTIONS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description,
                   k.mention_count AS mentions
            ORDER BY k.mention_count DESC, k.name
            """,
            email=email, lid=lms_id,
        ))

        resources = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})-[:HAS_RESOURCE]->(r:LMSResource)
            OPTIONAL MATCH (r)-[:MENTIONS]->(k:LMSConcept)
            WITH r, collect(DISTINCT k.name) AS concept_names
            RETURN r.resource_id AS id, r.title AS title, r.url AS url,
                   r.resource_type AS resource_type,
                   r.summary AS summary, r.material_kind AS kind,
                   r.prerequisites AS prerequisites,
                   r.learning_objectives AS objectives,
                   r.processed_at AS processed_at,
                   r.process_error AS process_error,
                   concept_names
            ORDER BY r.title
            """,
            email=email, lid=lms_id,
        ))

    return {
        "assignment": dict(asg),
        "concepts": [dict(c) for c in concepts],
        "resources": [dict(r) for r in resources],
        "counts": {
            "concepts": len(concepts),
            "resources": len(resources),
            "resources_processed": sum(1 for r in resources if r["processed_at"]),
        },
    }


# ---------------------------------------------------------------------------
# RAG chat — grounded against the assignment's own chunks + sibling materials
# linked by shared concepts.  Uses 768d Jina cosine similarity for retrieval
# and Qwen 3.6 27B for generation.
# ---------------------------------------------------------------------------

class AssignmentChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None  # [{role, content}, ...]
    top_k: int = 6


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two equal-length vectors.  Both Jina output is
    L2-normalized, so a plain dot product would suffice — but we don't
    fully trust upstream and the cost is identical."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for i in range(len(a)):
        dot += a[i] * b[i]
        na += a[i] * a[i]
        nb += b[i] * b[i]
    if na == 0 or nb == 0:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


async def _embed_question(text: str) -> list[float]:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(JINA_EMBED_URL,
                         json={"model": JINA_EMBED_MODEL, "input": [text]})
        r.raise_for_status()
        data = r.json()
    return data["data"][0]["embedding"]


def _candidate_chunks(*, email: str, lms_id: str) -> list[dict]:
    """Pull every chunk that's plausibly relevant: chunks belonging to
    THIS assignment, plus chunks for materials linked by shared concepts
    (sibling materials in the course that cover the same ideas).

    We do the cosine ranking in Python because Neo4j community doesn't
    have a native vector index — and our chunk universe is bounded
    (215 today, low hundreds even at scale)."""
    driver = get_neo4j()
    with driver.session() as s:
        # 1. Direct chunks on the assignment
        own = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})-[:HAS_CHUNK]->(c:LMSChunk)
            RETURN c.id AS id, c.text AS text, c.embedding AS embedding,
                   a.title AS material_title, 'this_assignment' AS source
            """,
            e=email, lid=lms_id,
        ))

        # 2. Chunks from sibling materials that share concepts with this
        #    assignment.  Limited to the same course to keep retrieval focused.
        siblings = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})-[:MENTIONS]->(k:LMSConcept)
            MATCH (course:LMSCourse {student_email: $e, lms_id: a.course_lms_id})
            MATCH (course)-[:HAS_RESOURCE|HAS_ASSIGNMENT*1..2]->(m)-[:HAS_CHUNK]->(c:LMSChunk)
            WHERE m <> a AND (m:LMSResource OR m:LMSAssignment)
              AND (m)-[:MENTIONS]->(k)
            RETURN DISTINCT c.id AS id, c.text AS text, c.embedding AS embedding,
                   coalesce(m.title, m.name) AS material_title,
                   labels(m)[0] AS source
            LIMIT 60
            """,
            e=email, lid=lms_id,
        ))
    seen: set[str] = set()
    out: list[dict] = []
    for row in own + siblings:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        out.append(dict(row))
    return out


@router.post("/lms/assignment/{lms_id}/chat")
async def assignment_chat(lms_id: str, body: AssignmentChatRequest, request: Request):
    """RAG-grounded chat about a specific assignment.

    Pipeline:
      1. Embed the user's question (768d Jina).
      2. Pull candidate chunks: the assignment's own chunks + sibling
         materials in the course that share concepts.
      3. Rank by cosine similarity, take top_k.
      4. Build a Qwen prompt with the retrieved chunks as grounding context.
      5. Return the answer + the chunks we used for transparency.

    Falls back gracefully when there are no chunks (e.g. an exam stub) by
    grounding on the assignment's synthesized summary + course concepts.
    """
    from app.qwen import chat_json as qwen_chat_json, QwenError

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")

    driver = get_neo4j()
    with driver.session() as s:
        asg = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            RETURN a.title AS title, a.summary AS summary,
                   a.material_kind AS kind, a.points AS points,
                   a.due_date AS due, a.course_lms_id AS course_lms_id,
                   a.synthesized AS synthesized
            """,
            e=email, lid=lms_id,
        ).single()
    if not asg:
        raise HTTPException(404, "Assignment not found")

    # 1. Retrieval
    candidates = _candidate_chunks(email=email, lms_id=lms_id)
    citations: list[dict] = []
    if candidates:
        try:
            qvec = await _embed_question(question)
        except (httpx.HTTPError, KeyError) as e:
            raise HTTPException(503, f"Embed service unavailable: {e}")
        scored = [
            {**c, "score": _cosine(qvec, c.get("embedding") or [])}
            for c in candidates
        ]
        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[: body.top_k]
        citations = [
            {
                "chunk_id": c["id"],
                "material_title": c["material_title"],
                "source": c["source"],
                "score": round(c["score"], 4),
                "preview": (c["text"] or "")[:200],
            }
            for c in top
        ]
        context_blocks = "\n\n".join(
            f"[Source: {c['material_title']}]\n{c['text']}"
            for c in top
        )
    else:
        # Stub assignment fallback — no chunks, but we still have a synthesized
        # summary and the course's concept inventory.
        with driver.session() as s:
            concepts = list(s.run(
                """
                MATCH (c:LMSCourse {student_email: $e, lms_id: $cid})-[:COVERS]->(k:LMSConcept)
                RETURN k.name AS name, k.description AS description
                ORDER BY k.mention_count DESC LIMIT 15
                """,
                e=email, cid=asg["course_lms_id"],
            ))
        concept_lines = "\n".join(
            f"- {c['name']}: {(c['description'] or '')[:120]}"
            for c in concepts
        )
        context_blocks = (
            f"[Synthesized summary] {asg['summary'] or '(none)'}\n\n"
            f"[Course concept inventory]\n{concept_lines or '(none extracted yet)'}"
        )

    # 2. Generation — force JSON-mode output so we get a clean answer field
    # and don't have to fight Qwen's reasoning preamble.
    history = body.history or []
    system = (
        "/no_think\n"
        "You are a study coach helping a college student understand a specific "
        "assignment.  Answer using ONLY the retrieved context below.  Be "
        "concrete and pedagogical — explain the underlying idea before giving "
        "the answer.  Cite materials by their title.  If the context doesn't "
        "cover the question, say so plainly and suggest what to look up.\n\n"
        "Output ONLY a JSON object with key \"answer\" (string).  No reasoning, "
        "no preamble, no code fences — just the JSON object."
    )
    user_payload = (
        f"Assignment: {asg['title']}\n"
        f"Type: {asg['kind'] or 'assignment'}"
        f"{'  (synthesized — no native description)' if asg['synthesized'] else ''}\n"
        f"Points: {asg['points']}\n"
        f"Due: {asg['due']}\n\n"
        f"Retrieved context:\n---\n{context_blocks}\n---\n\n"
        f"Student question: {question}\n\n"
        f"Respond with ONLY a JSON object: {{\"answer\": \"...\"}}"
    )
    messages = [{"role": "system", "content": system}]
    for h in history[-6:]:  # carry recent turns only
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_payload})

    try:
        bundle = await qwen_chat_json(messages, max_tokens=1500, temperature=0.3)
    except QwenError as e:
        raise HTTPException(503, f"Qwen unavailable: {e}")

    answer = (bundle.get("answer") if isinstance(bundle, dict) else "") or ""

    return {
        "ok": True,
        "answer": answer.strip(),
        "citations": citations,
        "assignment": {
            "lms_id": lms_id,
            "title": asg["title"],
            "kind": asg["kind"],
            "synthesized": bool(asg["synthesized"]),
        },
        "fallback": not bool(citations),
    }


# ---------------------------------------------------------------------------
# Briefing — the auto-greet shown when a student clicks into an assignment.
# Combines the Qwen summary, due-date context, and a ranked list of "the
# materials most worth opening" so the chat starts with a clear plan, not
# an empty prompt.
# ---------------------------------------------------------------------------

@router.get("/lms/assignment/{lms_id}/references")
async def assignment_references(lms_id: str, request: Request):
    """Fast endpoint: return the ranked list of relevant materials for an
    assignment WITHOUT calling Qwen.  Used by the viewport to render
    references immediately so the student isn't waiting on the LLM."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    refs = _build_top_references(email, lms_id)
    return {"ok": True, "references": refs}


@router.post("/lms/assignment/{lms_id}/briefing")
async def assignment_briefing(lms_id: str, request: Request):
    """Generate the opening agent message for an assignment.

    Returns:
      - opening_message: "Here's what you need to do + the references that
        matter most." Generated by Qwen against the assignment's chunks +
        sibling chunks linked by shared concepts.
      - top_references: ranked list of materials with a one-line "why this
        matters" explanation per item.

    Cached on the LMSAssignment node as briefing_text + briefing_built_at —
    second click is instant.  Re-runs only when stale (>7 days) or missing.
    """
    from datetime import datetime, timedelta, timezone
    from app.qwen import chat_json as qwen_chat_json, QwenError

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        asg = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            RETURN a.title AS title, a.summary AS summary, a.material_kind AS kind,
                   a.points AS points, a.due_date AS due, a.html_url AS url,
                   a.course_lms_id AS course_lms_id,
                   a.synthesized AS synthesized,
                   a.briefing_text AS briefing_cached,
                   a.briefing_built_at AS briefing_built_at,
                   a.prerequisites AS prerequisites,
                   a.learning_objectives AS objectives
            """,
            e=email, lid=lms_id,
        ).single()
    if not asg:
        raise HTTPException(404, "Assignment not found")

    # Cache check — return cached briefing if fresh.
    if asg["briefing_cached"] and asg["briefing_built_at"]:
        try:
            built = datetime.fromisoformat(asg["briefing_built_at"].replace("Z", "+00:00"))
            if datetime.now(timezone.utc) - built < timedelta(days=7):
                refs = _build_top_references(email, lms_id)
                return {
                    "ok": True,
                    "opening_message": asg["briefing_cached"],
                    "top_references": refs,
                    "cached": True,
                    "assignment": {"title": asg["title"], "kind": asg["kind"],
                                   "synthesized": bool(asg["synthesized"])},
                }
        except (ValueError, AttributeError):
            pass  # Stale or malformed — regenerate

    # Build references list — these become both the prompt context AND the
    # UI list of "key materials to open before starting."
    refs = _build_top_references(email, lms_id)

    # Compose the prompt.  Pre-loaded with what we already know about the
    # assignment so Qwen doesn't have to retrieve from scratch.
    summary = (asg["summary"] or "").strip()
    prereq = asg["prerequisites"] or []
    objectives = asg["objectives"] or []
    refs_block = "\n".join(
        f"- [{r['title']}] ({r.get('kind') or 'material'})"
        + (f": {r['preview'][:160]}" if r.get("preview") else "")
        for r in refs[:6]
    ) or "- (no references found yet)"

    system = (
        "You are an academic study coach.  Write a brief, action-oriented "
        "briefing for a college student about to start an assignment.  Use "
        "the assignment summary and the list of available reference "
        "materials — do NOT invent content.  Output a JSON object with key "
        "\"message\" (string).  No reasoning, no preamble, no code fences."
    )
    user = (
        f"Assignment: {asg['title']}\n"
        f"Type: {asg['kind'] or 'assignment'}\n"
        f"Points: {asg['points']}\n"
        f"Due: {asg['due']}\n"
        f"\nSummary of the assignment:\n{summary or '(none recorded)'}\n"
        f"\nKey objectives:\n{chr(10).join('- ' + o for o in objectives[:4]) or '(none)'}\n"
        f"\nPrerequisites a student should already know:\n{chr(10).join('- ' + p for p in prereq[:4]) or '(none)'}\n"
        f"\nAvailable reference materials in the graph:\n{refs_block}\n"
        f"\nWrite a 4–6 sentence briefing that:\n"
        f"  1. States what the student needs to DO (in plain terms).\n"
        f"  2. Calls out the 2–3 most important references by title, with one phrase each on why.\n"
        f"  3. Notes the due date if soon, otherwise just acknowledges it.\n"
        f"  4. Ends with an open prompt like 'Ask me anything — I can quiz you, walk through a tricky part, or compare against your past graded work.'\n"
        f"\nReturn ONLY a JSON object: {{\"message\": \"...\"}}"
    )

    try:
        bundle = await qwen_chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=1200, temperature=0.3,
        )
    except QwenError as e:
        raise HTTPException(503, f"Qwen unavailable: {e}")

    msg = (bundle.get("message") if isinstance(bundle, dict) else "") or ""
    msg = msg.strip()
    if not msg:
        # Defensive fallback — never let an empty briefing land in the UI.
        msg = (
            f"Here's a quick plan for **{asg['title']}**: "
            f"{summary or 'this assignment has no recorded summary yet.'} "
            f"Open the references below and ask me anything — I can quiz "
            f"you, walk through a tricky part, or compare against your past "
            f"graded work."
        )

    # Cache it on the node.
    with driver.session() as s:
        s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            SET a.briefing_text = $msg,
                a.briefing_built_at = $now
            """,
            e=email, lid=lms_id, msg=msg,
            now=datetime.now(timezone.utc).isoformat(),
        )

    return {
        "ok": True,
        "opening_message": msg,
        "top_references": refs,
        "cached": False,
        "assignment": {"title": asg["title"], "kind": asg["kind"],
                       "synthesized": bool(asg["synthesized"])},
    }


def _build_top_references(email: str, lms_id: str) -> list[dict]:
    """Rank materials by relevance to an assignment.

    Uses two signals:
      1. Concept overlap — count of LMSConcepts the material shares with
         the assignment.  More overlap = more relevant.
      2. Direct attachment — materials linked to the assignment via
         HAS_RESOURCE bypass concept overlap and rank highest.

    Returns up to 8 items: title, url, kind, summary preview, score, reason.
    """
    driver = get_neo4j()
    with driver.session() as s:
        rows = list(s.run(
            """
            // Direct attachments (HAS_RESOURCE on the assignment itself)
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            OPTIONAL MATCH (a)-[:HAS_RESOURCE]->(direct:LMSResource)
            WITH a, collect(DISTINCT {
                resource_id: direct.resource_id,
                title: direct.title,
                url: direct.url,
                kind: direct.material_kind,
                summary: direct.summary,
                source: 'attached'
            }) AS direct_refs

            // Sibling materials in the same course that share concepts with
            // this assignment.  Count shared concepts as the relevance score.
            MATCH (a)-[:MENTIONS]->(k:LMSConcept)
            MATCH (course:LMSCourse {student_email: $e, lms_id: a.course_lms_id})
            MATCH (course)-[:HAS_RESOURCE|HAS_ASSIGNMENT*1..2]->(sib)-[:MENTIONS]->(k)
            WHERE sib <> a AND (sib:LMSResource OR sib:LMSAssignment)
            WITH a, direct_refs, sib,
                 count(DISTINCT k) AS shared_concepts,
                 collect(DISTINCT k.name)[..3] AS shared_names
            WITH a, direct_refs, sib, shared_concepts, shared_names
            ORDER BY shared_concepts DESC LIMIT 8
            RETURN direct_refs,
                   collect({
                       resource_id: coalesce(sib.resource_id, sib.lms_id),
                       title: coalesce(sib.title, sib.name),
                       url: sib.url,
                       kind: sib.material_kind,
                       summary: sib.summary,
                       shared: shared_concepts,
                       shared_names: shared_names,
                       source: 'sibling'
                   }) AS sibling_refs
            """,
            e=email, lid=lms_id,
        ))
    if not rows:
        return []
    row = rows[0]
    direct = [r for r in (row["direct_refs"] or []) if r.get("title")]
    siblings = [r for r in (row["sibling_refs"] or []) if r.get("title")]
    out: list[dict] = []
    seen: set[str] = set()
    for r in direct:
        rid = r.get("resource_id") or r.get("title")
        if rid in seen:
            continue
        seen.add(rid)
        out.append({
            "id": rid,
            "title": r["title"],
            "url": r.get("url"),
            "kind": r.get("kind"),
            "preview": (r.get("summary") or "")[:200],
            "reason": "Attached to this assignment",
            "score": 1.0,
        })
    for r in siblings:
        rid = r.get("resource_id") or r.get("title")
        if rid in seen:
            continue
        seen.add(rid)
        shared = r.get("shared") or 0
        names = r.get("shared_names") or []
        reason = (
            f"Shares {shared} concept{'s' if shared != 1 else ''}"
            + (f": {', '.join(names[:2])}" if names else "")
        )
        out.append({
            "id": rid,
            "title": r["title"],
            "url": r.get("url"),
            "kind": r.get("kind"),
            "preview": (r.get("summary") or "")[:200],
            "reason": reason,
            "score": min(0.95, shared / 10.0 + 0.4),
        })
    return out[:8]


# ---------------------------------------------------------------------------
# Completion — student-driven "I'm done with this" flag.  Mastery progress
# (per-objective checkboxes) is intentionally kept client-side in
# localStorage; only the final completion state is server-authoritative
# so it shows up across devices and on the dashboard tree.
# ---------------------------------------------------------------------------

class AssignmentCompleteRequest(BaseModel):
    completed: bool = True
    notepad_text: str | None = None
    objectives_done: list[int] | None = None  # indices of mastered objectives


@router.post("/lms/assignment/{lms_id}/complete")
async def assignment_complete(lms_id: str, body: AssignmentCompleteRequest, request: Request):
    """Mark the assignment as complete (or revert) and snapshot the
    student's notepad text + which objectives they've mastered.

    Idempotent — safe to call repeatedly with body.completed=true."""
    from datetime import datetime, timezone
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            SET a.completed_at = CASE WHEN $completed THEN $now ELSE null END,
                a.completed_by_student = $completed,
                a.notepad_text = coalesce($notepad, a.notepad_text),
                a.objectives_done = coalesce($obj_done, a.objectives_done)
            RETURN a.completed_at AS completed_at,
                   coalesce(a.notepad_text, '') AS notepad_text,
                   coalesce(a.objectives_done, []) AS objectives_done
            """,
            e=email, lid=lms_id,
            completed=body.completed,
            now=datetime.now(timezone.utc).isoformat(),
            notepad=body.notepad_text,
            obj_done=body.objectives_done,
        ).single()
    if not r:
        raise HTTPException(404, "Assignment not found")
    return {
        "ok": True,
        "completed_at": r["completed_at"],
        "notepad_text": r["notepad_text"],
        "objectives_done": r["objectives_done"],
    }


# ---------------------------------------------------------------------------
# Material preview — serves cached chunk text so the student can read the
# content inline, without ever leaving the viewport.  This is the heart of
# the "consolidated learning environment" — no escape hatches to external
# tabs, every reference opens here.
# ---------------------------------------------------------------------------

@router.get("/lms/material/{material_id}/preview")
async def material_preview(material_id: str, request: Request):
    """Return the cached text + metadata for a material so the UI can
    render it inline.  Works for both :LMSResource (resource_id) and
    :LMSAssignment (lms_id) nodes."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (m {student_email: $e})
            WHERE (m.resource_id = $mid OR m.lms_id = $mid)
              AND (m:LMSResource OR m:LMSAssignment)
            WITH m LIMIT 1
            OPTIONAL MATCH (m)-[:HAS_CHUNK]->(c:LMSChunk)
            WITH m, c ORDER BY c.position
            WITH m, collect(c.text) AS chunks
            OPTIONAL MATCH (m)-[:MENTIONS]->(k:LMSConcept)
            WITH m, chunks, collect(DISTINCT k.name)[..15] AS concept_names
            RETURN coalesce(m.title, m.name) AS title,
                   m.summary AS summary,
                   m.material_kind AS kind,
                   labels(m)[0] AS node_label,
                   m.resource_id AS resource_id,
                   m.lms_id AS lms_id,
                   m.learning_objectives AS objectives,
                   chunks, concept_names
            """,
            e=email, mid=material_id,
        ).single()
    if not row:
        raise HTTPException(404, "Material not found")
    full_text = "\n\n".join(t for t in (row["chunks"] or []) if t)
    return {
        "id": row["resource_id"] or row["lms_id"],
        "title": row["title"],
        "summary": row["summary"] or "",
        "kind": row["kind"],
        "node_label": row["node_label"],
        "concepts": row["concept_names"] or [],
        "objectives": row["objectives"] or [],
        "text": full_text,
        "char_count": len(full_text),
        "chunk_count": len([c for c in (row["chunks"] or []) if c]),
    }


@router.get("/lms/course/{course_lms_id}/concepts")
async def course_concepts(course_lms_id: str, request: Request):
    """Return the semantic-understanding payload for one course:
    concept cloud (with mention counts), per-material summaries, and
    aggregated prerequisites/objectives."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    driver = get_neo4j()
    with driver.session() as s:
        course = s.run(
            "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
            "RETURN c.title AS title, c.code AS code",
            email=email, cid=course_lms_id,
        ).single()
        if not course:
            raise HTTPException(404, "Course not found")

        concepts = list(s.run(
            """
            MATCH (c:LMSCourse {student_email: $email, lms_id: $cid})-[:COVERS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description,
                   k.mention_count AS mentions
            ORDER BY k.mention_count DESC, k.name
            """,
            email=email, cid=course_lms_id,
        ))

        materials = list(s.run(
            """
            MATCH (c:LMSCourse {student_email: $email, lms_id: $cid})
              -[:HAS_RESOURCE|HAS_ASSIGNMENT*1..2]->(m)
            WHERE m.processed_at IS NOT NULL AND m.summary IS NOT NULL
            RETURN coalesce(m.title, m.name) AS title, m.url AS url,
                   m.summary AS summary, m.material_kind AS kind,
                   m.prerequisites AS prerequisites,
                   m.learning_objectives AS objectives
            ORDER BY m.material_kind, title
            """,
            email=email, cid=course_lms_id,
        ))

    return {
        "course": dict(course),
        "concepts": [dict(c) for c in concepts],
        "materials": [dict(m) for m in materials],
        "counts": {
            "concepts": len(concepts),
            "materials_processed": len(materials),
        },
    }
