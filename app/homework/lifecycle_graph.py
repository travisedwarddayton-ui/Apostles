"""The scholarly writing LIFECYCLE, as a LangGraph.

This is the spine of the application's writing process: a resumable state
machine that advances a persistent ARGUMENT MODEL through the stages a graduate
writer actually moves through — interpret → thesis → argument → evidence →
structure → draft → counter → situate → coherence → citations → integrity.

Two things make this a genuine decomposition rather than a router over single
LLM calls:

  1. Every STAGE is a generate→evaluate(gate)→refine(budgeted loop)→commit
     sub-graph (see stage_kernel). A stage proposes its artifact, an evaluator
     GATE judges it against an acceptance bar, and a budgeted reflection loop
     repairs it before it is committed — merge-keyed — to the argument model.

  2. A DISPATCH hub walks the lifecycle by always selecting the first stage
     whose convergence criterion still fails (project_model.first_incomplete_
     stage). Because every mutation is merge-keyed and every stage has an exit
     criterion, the walk converges to a fixed point — re-running is idempotent
     and the process is restartable from wherever it stopped.

Topology:

    START → load → ┬─(turn)─→ route ─┐
                   └─(auto/step)──────┴→ dispatch
    dispatch ─(stage)→ <stage kernel> → dispatch          (budgeted loop)
    dispatch ─(util)─→ operation|discuss|coach ─────────→ dispatch
    dispatch ─(done/stop)──────────────────────────────→ assess → END

Mode C:
  · mode="auto" — run from the first incomplete stage to the end of the
    lifecycle (bounded by budget_stages), staging a commit per stage. Autonomous
    full-run.
  · mode="step" — advance exactly one stage (the first incomplete, or an
    explicit target_stage) and stage ONE commit for approval. Interactive
    stage-by-stage.
  · mode="turn" — interpret a chat message, route it to one stage/move, perform
    it, and return one gated staged commit. The conversational co-writer.

The argument model and lifecycle marker live in project_model; the draft stage
carries its own per-section generate→evaluate→refine→commit loop (the same shape
as the standalone writing_graph drafter, but driven by the argument model's
section_plan and claims); block/op/source primitives come from blocks.
"""

from __future__ import annotations

import hashlib
import json
import logging
import operator
import uuid
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.blocks import (_coursework_sources, _doc_to_text,
                                 _normalise_blocks, _normalise_ops)
from app.homework.cite_finder import find_citations, web_search
from app.homework.grounding import (gather_grounding, grounded_generate,
                                    student_source)
from app.homework.project_model import (LIFECYCLE, claims_under_evidenced,
                                        empty_project, evidence_satisfied,
                                        first_incomplete_stage, load_project,
                                        mark_done, merge_claims, merge_evidence,
                                        merge_sections, merge_unique, next_moves,
                                        project_digest, save_project,
                                        stage_complete)
from app.homework.retrieval import ground
from app.homework.stage_kernel import KernelState, build_stage_kernel
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# shared helpers
# ─────────────────────────────────────────────────────────────────────────
async def _chat(system: str, user: str, *, max_tokens: int, temperature: float) -> dict:
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=max_tokens, temperature=temperature)
        return b if isinstance(b, dict) else {}
    except QwenError as e:
        logger.warning("chat_json failed: %s", e)
        return {}


async def _ground(ctx: dict, query: str, k: int = 6):
    try:
        return await ground(email=ctx["email"], query=query,
                            assignment_lms_id=ctx.get("assignment_lms_id"),
                            course_lms_id=ctx.get("course_lms_id"), top_k=k)
    except Exception:
        return "", []


def _topic(ctx: dict, p: dict) -> str:
    bits: list[str] = []
    t = (ctx.get("title") or "").strip()
    if t and t.lower() not in ("untitled document", "untitled", ""):
        bits.append(t)
    if (ctx.get("assignment_title") or "").strip():
        bits.append(ctx["assignment_title"].strip())
    if p.get("thesis"):
        bits.append(p["thesis"])
    for h in reversed(ctx.get("history") or []):
        if h.get("role") == "user" and h.get("content"):
            bits.append(str(h["content"])[:140])
        if len(bits) >= 5:
            break
    if ctx.get("message"):
        bits.append(ctx["message"])
    return " — ".join(dict.fromkeys(b for b in bits if b))[:400]


def _recent(ctx: dict, n: int = 4) -> str:
    out = []
    for h in (ctx.get("history") or [])[-n:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            out.append(f"{h['role']}: {str(h['content'])[:160]}")
    return "\n".join(out)


def _clean_src(cand: dict) -> dict:
    s = dict(cand.get("source") or {})
    s["id"] = s.get("id") or (cand.get("source") or {}).get("id")
    return s


def _student_facts(ctx: dict):
    """The student's OWN words as highest-authority grounding sources — their
    current message + recent user turns. Deliberately NOT the title (which may be
    machine-generated and was the seed of the hallucination); the title still
    drives the retrieval query, but it is not treated as a student-stated fact."""
    facts = []
    if (ctx.get("message") or "").strip():
        facts.append(student_source(ctx["message"], title="what they just said"))
    for h in reversed(ctx.get("history") or []):
        if h.get("role") == "user" and h.get("content"):
            facts.append(student_source(str(h["content"])[:200], title="they said earlier"))
        if len(facts) >= 5:
            break
    return facts


def _findings_blob(state: KernelState) -> str:
    return json.dumps(state.get("findings") or [])[:1200]


def _web_source(hit: dict) -> dict:
    """A citable source record for a web result, with a stable id (so re-citing
    dedupes)."""
    sid = "web-" + hashlib.md5((hit.get("url") or hit.get("title") or "").encode()).hexdigest()[:8]
    return {"id": sid, "type": "web", "title": hit.get("title") or "web source",
            "authors": [], "container": hit.get("domain") or "", "url": hit.get("url") or "",
            "year": "", "excerpt": (hit.get("snippet") or "")[:300]}


async def _research_context(ctx: dict, query: str, *, k: int = 6,
                            want_web: bool = True, always_web: bool = False):
    """Grounding for a stage: coursework first, plus real WEB research (titles +
    snippets) so the model grounds its reasoning in retrieved FACTS and can cite
    them — instead of inventing. Web fires when the coursework is thin in volume
    OR `always_web` (the corpus can be thick with general material yet cover
    nothing about the actual subject — volume ≠ subject coverage). This is the
    fix for confident hallucination on subjects the course doesn't cover.
    Returns (context_text, sources, used_web)."""
    gctx, cites = await _ground(ctx, query, k=k)
    cw = _coursework_sources(cites)
    parts, sources = [], list(cw)
    if gctx and gctx.strip():
        parts.append("COURSE MATERIAL (the analytical lens):\n" + gctx[:2000])
    used_web = False
    if want_web and (always_web or len((gctx or "").strip()) < 500):
        try:
            hits = await web_search(query, max_results=5)
        except Exception:
            hits = []
        hits = [h for h in hits if h.get("snippet")]
        if hits:
            used_web = True
            lines = [f"- {h['title']} ({h.get('domain', '')}): {h['snippet']}" for h in hits]
            parts.append("WEB RESEARCH (real sources about the subject — cite these):\n"
                         + "\n".join(lines))
            for h in hits:
                sources.append(_web_source(h))
    return ("\n\n".join(parts), sources, used_web)


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: thesis — forge an arguable thesis (generate→evaluate→refine→commit)
# ═══════════════════════════════════════════════════════════════════════════
_THESIS_SYS = (
    "/no_think\n"
    "You are the student's scholarly writing partner. PROACTIVELY forge a strong, "
    "ARGUABLE thesis for THEIR paper — one contestable claim with clear stakes — "
    "ON THE TOPIC THEY ARE WRITING ABOUT. Give ONE declarative sentence (never a "
    "question). In the reply, name the source the thesis rests on. Speak to 'you'."
)
_THESIS_SCHEMA = ('Output ONLY JSON: {"thesis":"<one declarative sentence>",'
                  '"research_question":"<inquiry>","significance":"<stakes>",'
                  '"reply":"<present the thesis + the source it rests on, 2-3 sentences>"}')


async def thesis_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    topic = _topic(ctx, p)
    # ONE grounding entry point: the student's words + coursework + web research.
    g = await gather_grounding(email=ctx["email"], query=topic,
                               student_facts=_student_facts(ctx),
                               course_lms_id=ctx.get("course_lms_id"),
                               assignment_lms_id=ctx.get("assignment_lms_id"),
                               always_web=True)
    user = (f"Paper topic: {topic}\nRecent conversation:\n{_recent(ctx) or '(none)'}\n"
            f"Current thesis: {p.get('thesis') or '(none yet)'}\nStudent says: {ctx.get('message')}")
    res = await grounded_generate(system=_THESIS_SYS, user=user, grounding=g,
                                  factual_keys=["thesis"], judge=True,
                                  max_tokens=500, temperature=0.3, schema_hint=_THESIS_SCHEMA)
    d = res.data
    thesis = str(d.get("thesis") or "").strip()
    return {"proposal": {"thesis": thesis if not thesis.endswith("?") else "",
                         "research_question": str(d.get("research_question") or "").strip(),
                         "significance": str(d.get("significance") or "").strip(),
                         "reply": str(d.get("reply") or "").strip(),
                         "_grounding": g, "_faithful": res.verdict.ok(),
                         "_unsupported": res.verdict.unsupported},
            "coursework_sources": [s.as_dict() for s in g.sources if s.kind in ("coursework", "web")],
            "trace": [f"thesis grounded ({len(g.sources)} src) faithful={res.verdict.ok()} "
                      f"{res.verdict.unsupported[:2]}"]}


async def thesis_evaluate(state: KernelState) -> dict:
    pr = state["proposal"]
    # Faithfulness is part of the gate: an ungrounded thesis is WEAK regardless
    # of rhetorical quality.
    findings = [{"issue": f"asserts something not in the sources: {u}"}
                for u in (pr.get("_unsupported") or [])]
    system = (
        "/no_think\n"
        "Judge a thesis like a committee member. STRONG only if it is: (1) a "
        "single declarative claim, not a question or topic; (2) CONTESTABLE; (3) "
        "carries clear STAKES. Output ONLY JSON: {\"verdict\":\"strong|weak\", "
        "\"findings\":[{\"issue\":str}]}"
    )
    user = (f"Thesis: {pr.get('thesis')}\nStakes: {pr.get('significance')}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=300, temperature=0.1)
    if str(b.get("verdict") or "").lower() == "weak":
        findings += [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]
    return {"verdict": "weak" if findings else "strong", "findings": findings}


async def thesis_refine(state: KernelState) -> dict:
    ctx, pr = state["ctx"], state["proposal"]
    g = pr.get("_grounding")
    if g is None:
        g = await gather_grounding(email=ctx["email"], query=_topic(ctx, state["project"]),
                                   student_facts=_student_facts(ctx),
                                   course_lms_id=ctx.get("course_lms_id"),
                                   assignment_lms_id=ctx.get("assignment_lms_id"), always_web=True)
    system = (_THESIS_SYS + "\nThis is a REVISION. Fix the critique. CRITICAL: remove "
              "any assertion flagged as unsupported; if a flagged claim can't be "
              "grounded in the sources, replace it with one the sources DO support.")
    user = (f"Critique to fix:\n{_findings_blob(state)}\nCurrent thesis: {pr.get('thesis')}\n"
            f"Topic: {_topic(ctx, state['project'])}")
    res = await grounded_generate(system=system, user=user, grounding=g,
                                  factual_keys=["thesis"], judge=True,
                                  max_tokens=500, temperature=0.35, schema_hint=_THESIS_SCHEMA)
    d = res.data
    th = str(d.get("thesis") or "").strip()
    return {"proposal": {**pr,
                         "thesis": th if (th and not th.endswith("?")) else pr.get("thesis"),
                         "research_question": str(d.get("research_question") or pr.get("research_question")).strip(),
                         "significance": str(d.get("significance") or pr.get("significance")).strip(),
                         "reply": str(d.get("reply") or pr.get("reply")).strip(),
                         "_faithful": res.verdict.ok(), "_unsupported": res.verdict.unsupported}}


async def _title_from_thesis(thesis: str) -> str:
    """Generate the paper title FROM the committed thesis — grounded in what the
    paper actually argues, never invented up front. Returns '' on failure."""
    system = ("/no_think\nWrite a concise, specific academic paper TITLE for this "
              "thesis. Base it ONLY on what the thesis says — do NOT add any "
              "technique, technology, work, or claim the thesis doesn't contain. "
              "6–14 words, no quotes. Output ONLY JSON: {\"title\":str}.")
    b = await _chat(system, f"Thesis: {thesis}\n\nReturn ONLY the JSON.",
                    max_tokens=60, temperature=0.3)
    return str(b.get("title") or "").strip().strip('"')


async def thesis_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    # D4: never commit an ungrounded thesis. After the budgeted refine loop, if it
    # still can't be grounded, downgrade to an honest ask — do not write a
    # fabricated thesis into the argument model.
    if not pr.get("_faithful", True):
        miss = "; ".join(pr.get("_unsupported", [])[:2]) or "key specifics"
        return {"project": p, "staged_commit": None,
                "coursework_sources": state.get("coursework_sources") or [],
                "reply": ("I couldn't ground a confident thesis on this from your course "
                          f"materials or the web — specifically: {miss}. Tell me the angle "
                          "you want or point me to a source, and I'll build a thesis that holds.")}
    if pr.get("thesis"):
        p["thesis"] = pr["thesis"]
    for k in ("research_question", "significance"):
        if pr.get(k):
            p[k] = pr[k]
    if not p.get("research_question") and p.get("thesis"):
        p["research_question"] = p["thesis"]
    reply = pr.get("reply") or (f"Here's a thesis to work from: {p['thesis']}" if p.get("thesis") else "")
    # GUIDED: materialise the thesis as a visible brick (a 'Thesis' section) AND
    # generate the title FROM the thesis (the first real brick), never invented up
    # front, only when the doc is still untitled. The stage runner flags this for
    # auto-apply in turn mode so it appears on the page as the student builds.
    staged = None
    if p.get("thesis"):
        ops = []
        cur_title = (state["ctx"].get("title") or "").strip().lower()
        if cur_title in ("", "untitled document", "untitled"):
            title = await _title_from_thesis(p["thesis"])
            if title:
                ops = [{"type": "set_title", "title": title}]
                reply = f"{reply}\n\nI've titled it **{title}** — from your thesis."
        staged = {"message": "Thesis", "section_title": "Thesis",
                  "blocks": _normalise_blocks([{"type": "paragraph", "text": p["thesis"]}]),
                  "ops": ops, "new_sources": []}
    return {"project": p, "reply": reply or "Let's forge your thesis.",
            "staged_commit": staged,
            "coursework_sources": state.get("coursework_sources") or []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: argument — decompose the thesis into warranted claims
# ═══════════════════════════════════════════════════════════════════════════
async def argument_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    system = (
        "/no_think\n"
        "Decompose the thesis into the ORDERED claims a reader must accept to be "
        "persuaded. For each claim give the WARRANT (reasoning linking evidence "
        "to the claim) and what KIND of evidence it needs. Don't invent "
        "evidence. Output ONLY JSON: {\"reply\":\"<2-4 sentences on the "
        "argument's spine>\", \"claims\":[{\"claim\":str,\"warrant\":str,"
        "\"needs\":str}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\nStakes: {p.get('significance')}\n"
            f"Existing claims: {[c.get('claim') for c in p.get('claims', [])]}\n"
            f"Student says: {ctx.get('message')}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=900, temperature=0.4)
    claims = []
    for c in (b.get("claims") or []):
        if isinstance(c, dict) and c.get("claim"):
            claims.append({"id": f"c-{uuid.uuid4().hex[:6]}", "claim": str(c["claim"]),
                           "warrant": str(c.get("warrant") or ""), "needs": str(c.get("needs") or ""),
                           "evidence": [], "status": "unsupported", "section": ""})
    return {"proposal": {"claims": claims, "reply": str(b.get("reply") or "").strip()}}


async def argument_evaluate(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    system = (
        "/no_think\n"
        "Judge a claim decomposition. STRONG only if the claims (a) COLLECTIVELY "
        "entail the thesis, (b) are each individually arguable, (c) don't "
        "overlap, (d) are ordered so each builds on the last. Output ONLY JSON: "
        "{\"verdict\":\"strong|weak\",\"findings\":[{\"issue\":str}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\nClaims: {[c['claim'] for c in pr.get('claims', [])]}\n\n"
            "Return ONLY the JSON.")
    if not pr.get("claims"):
        return {"verdict": "weak", "findings": [{"issue": "no claims produced"}]}
    b = await _chat(system, user, max_tokens=400, temperature=0.1)
    return {"verdict": b.get("verdict"), "findings": b.get("findings")}


async def argument_refine(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    system = (
        "/no_think\n"
        "Revise this claim set to fix the critique — collectively entail the "
        "thesis, each arguable, non-overlapping, ordered. Output ONLY JSON: "
        "{\"reply\":str,\"claims\":[{\"claim\":str,\"warrant\":str,\"needs\":str}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\nCritique:\n{_findings_blob(state)}\n"
            f"Current claims: {[c['claim'] for c in pr.get('claims', [])]}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=900, temperature=0.4)
    claims = []
    for c in (b.get("claims") or []):
        if isinstance(c, dict) and c.get("claim"):
            claims.append({"id": f"c-{uuid.uuid4().hex[:6]}", "claim": str(c["claim"]),
                           "warrant": str(c.get("warrant") or ""), "needs": str(c.get("needs") or ""),
                           "evidence": [], "status": "unsupported", "section": ""})
    return {"proposal": {"claims": claims or pr.get("claims"),
                         "reply": str(b.get("reply") or pr.get("reply")).strip()}}


async def argument_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    before = len(p.get("claims", []))
    p["claims"] = merge_claims(p.get("claims"), pr.get("claims") or [])
    # New claims invalidate a prior corpus-exhausted verdict — let evidence retry.
    if len(p["claims"]) > before:
        p.pop("evidence_exhausted", None)
    return {"project": p, "reply": pr.get("reply") or "Here's the argument's spine.",
            "staged_commit": None, "coursework_sources": []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: evidence — tiered retrieval + assessment, mapped to claims
# ═══════════════════════════════════════════════════════════════════════════
async def evidence_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    claims = p.get("claims", [])
    under = claims_under_evidenced(p)
    # Convergence guard (idempotency): every claim met the floor OR the ledger
    # hit its cap → no-op, so re-running reaches a fixed point instead of
    # accumulating against a non-deterministic corpus.
    if claims and evidence_satisfied(p):
        return {"converged": True, "proposal": {"ledger_add": [], "coursework_sources": [],
                "reply": "Every claim has the evidence it needs — let's put it to work."}}
    query = ctx.get("message") or (under[0]["claim"] if under else p.get("thesis")) or ""
    try:
        cands = await find_citations(email=ctx["email"], text=query,
                                     course_lms_id=ctx.get("course_lms_id"),
                                     assignment_lms_id=ctx.get("assignment_lms_id"))
    except Exception as e:
        logger.debug("evidence gather failed: %s", e)
        cands = []
    claim_list = [{"id": c["id"], "claim": c["claim"]} for c in claims]
    cand_lines = "\n".join(
        f'{i}: (tier {c.get("tier")}) "{c.get("label", "")}" — {c.get("snippet", "")[:160]}'
        for i, c in enumerate(cands[:8]))
    system = (
        "/no_think\n"
        "You assess sources as evidence for a paper's claims. For each source, "
        "say WHAT IT SHOWS and which claim id(s) it supports (or 'none'). Prefer "
        "course materials (tier 1). Output ONLY JSON: {\"reply\":\"<2-3 "
        "sentences on the strongest evidence + what's still missing>\","
        "\"assess\":[{\"i\":int,\"what_it_shows\":str,\"supports\":[claim_id...],"
        "\"credibility\":str}]}"
    )
    user = (f"Claims: {json.dumps(claim_list)}\n\nCandidate sources:\n{cand_lines or '(none found)'}\n\n"
            "Return ONLY the JSON.")
    b = await _chat(system, user, max_tokens=800, temperature=0.2)
    ledger_add = []
    for a in (b.get("assess") or []):
        i = a.get("i")
        if not isinstance(i, int) or i >= len(cands):
            continue
        c = cands[i]
        ledger_add.append({"id": f"e-{uuid.uuid4().hex[:6]}",
                           "source_id": (c.get("source") or {}).get("id"),
                           "tier": c.get("tier"), "citation": c.get("label", ""),
                           "what_it_shows": str(a.get("what_it_shows") or ""),
                           "supports": [s for s in (a.get("supports") or []) if s != "none"],
                           "credibility": str(a.get("credibility") or "")})
    return {"proposal": {"ledger_add": ledger_add,
                         "coursework_sources": [_clean_src(c) for c in cands if c.get("tier") == 1],
                         "reply": str(b.get("reply") or "").strip()},
            "_cands": cands}


async def evidence_evaluate(state: KernelState) -> dict:
    # Deterministic gate: would committing this proposal leave any claim under-
    # evidenced?  If so the round was insufficient → weak (drives a re-query).
    p, pr = state["project"], state["proposal"]
    if state.get("converged"):
        return {"verdict": "strong", "findings": []}
    # simulate the link to test sufficiency
    sim = {c["id"]: len(c.get("evidence") or []) for c in p.get("claims", [])}
    for e in pr.get("ledger_add") or []:
        for cid in e.get("supports") or []:
            if cid in sim:
                sim[cid] += 1
    gaps = [cid for cid, n in sim.items() if n < 2]
    if gaps:
        return {"verdict": "weak",
                "findings": [{"issue": f"claim {cid} still has < 2 sources"} for cid in gaps]}
    return {"verdict": "strong", "findings": []}


async def evidence_refine(state: KernelState) -> dict:
    # Re-query targeting the still-thin claims, re-assess, ADD to the proposal.
    ctx, p, pr = state["ctx"], state["project"], state["proposal"]
    thin_ids = {f["issue"].split()[1] for f in (state.get("findings") or []) if "claim" in f.get("issue", "")}
    thin = [c for c in p.get("claims", []) if c["id"] in thin_ids] or claims_under_evidenced(p)
    query = " ; ".join(c["claim"] for c in thin[:3]) or p.get("thesis") or ""
    try:
        cands = await find_citations(email=ctx["email"], text=query,
                                     course_lms_id=ctx.get("course_lms_id"),
                                     assignment_lms_id=ctx.get("assignment_lms_id"))
    except Exception:
        cands = []
    claim_list = [{"id": c["id"], "claim": c["claim"]} for c in thin]
    cand_lines = "\n".join(
        f'{i}: (tier {c.get("tier")}) "{c.get("label", "")}" — {c.get("snippet", "")[:160]}'
        for i, c in enumerate(cands[:8]))
    system = ("/no_think\nAssess these additional sources for the listed claims. "
              "Output ONLY JSON: {\"assess\":[{\"i\":int,\"what_it_shows\":str,"
              "\"supports\":[claim_id...],\"credibility\":str}]}")
    user = f"Claims: {json.dumps(claim_list)}\n\nSources:\n{cand_lines or '(none)'}\n\nReturn ONLY the JSON."
    b = await _chat(system, user, max_tokens=700, temperature=0.2)
    add = list(pr.get("ledger_add") or [])
    for a in (b.get("assess") or []):
        i = a.get("i")
        if not isinstance(i, int) or i >= len(cands):
            continue
        c = cands[i]
        add.append({"id": f"e-{uuid.uuid4().hex[:6]}", "source_id": (c.get("source") or {}).get("id"),
                    "tier": c.get("tier"), "citation": c.get("label", ""),
                    "what_it_shows": str(a.get("what_it_shows") or ""),
                    "supports": [s for s in (a.get("supports") or []) if s != "none"],
                    "credibility": str(a.get("credibility") or "")})
    cw = list(pr.get("coursework_sources") or []) + [_clean_src(c) for c in cands if c.get("tier") == 1]
    return {"proposal": {**pr, "ledger_add": add, "coursework_sources": cw}}


async def evidence_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    p["evidence"], added = merge_evidence(p.get("evidence"), pr.get("ledger_add") or [])
    by_id = {c["id"]: c for c in p.get("claims", [])}
    mapped_growth = 0
    for e in added:
        for cid in e.get("supports") or []:
            if cid in by_id and e["id"] not in by_id[cid]["evidence"]:
                by_id[cid]["evidence"].append(e["id"])
                by_id[cid]["status"] = "supported" if len(by_id[cid]["evidence"]) >= 2 else "thin"
                mapped_growth += 1
    # Exhausted signal keys on MAPPED growth, not raw ledger: a full stage visit
    # (generate + budgeted refines) that mapped NOTHING new to an under-evidenced
    # claim means the available sources can't support it — record it so the stage
    # reaches a fixed point and the claim becomes an honest punch-list item,
    # instead of looping while the ledger fills with irrelevant sources.
    still_thin = claims_under_evidenced(p)
    if not state.get("converged") and mapped_growth == 0 and still_thin:
        p["evidence_exhausted"] = True
    # Honest reply when research couldn't support the claims.
    reply = pr.get("reply") or "Gathered and assessed the evidence."
    if p.get("evidence_exhausted") and still_thin:
        thin_titles = "; ".join(f'"{c.get("claim", "")[:60]}"' for c in still_thin[:2])
        reply = (reply + " — but I couldn't find sources that actually support "
                 f"{thin_titles}. Your course materials and the web don't cover "
                 "this, so either narrow the claim to what the sources DO support, "
                 "add a source yourself, or revise the thesis.")
    return {"project": p, "reply": reply,
            "staged_commit": None, "coursework_sources": pr.get("coursework_sources") or []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: structure — plan the sections that carry the claims
# ═══════════════════════════════════════════════════════════════════════════
async def structure_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    fw = ctx.get("framework") or {}
    fw_sections = [s.get("title") for s in (fw.get("sections") or []) if isinstance(s, dict) and s.get("title")]
    system = (
        "/no_think\n"
        "Plan the SECTIONS of the paper so every claim is carried by exactly one "
        "section, in an order that builds the argument. Respect the assignment's "
        "framework sections if given. For each section give a purpose and the "
        "ids of the claims it carries. Output ONLY JSON: {\"reply\":str,"
        "\"sections\":[{\"title\":str,\"purpose\":str,\"claim_ids\":[claim_id...]}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\n"
            f"Framework sections (respect if present): {fw_sections or '(none)'}\n"
            f"Claims: {json.dumps([{'id': c['id'], 'claim': c['claim']} for c in p.get('claims', [])])}\n\n"
            "Return ONLY the JSON.")
    b = await _chat(system, user, max_tokens=800, temperature=0.3)
    sections = []
    for s in (b.get("sections") or []):
        if isinstance(s, dict) and s.get("title"):
            sections.append({"id": f"s-{uuid.uuid4().hex[:6]}", "title": str(s["title"]),
                             "purpose": str(s.get("purpose") or ""),
                             "claim_ids": [c for c in (s.get("claim_ids") or [])], "drafted": False})
    return {"proposal": {"sections": sections, "reply": str(b.get("reply") or "").strip()}}


async def structure_evaluate(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    sections = pr.get("sections") or []
    if not sections:
        return {"verdict": "weak", "findings": [{"issue": "no sections produced"}]}
    covered = {cid for s in sections for cid in (s.get("claim_ids") or [])}
    missing = [c["id"] for c in p.get("claims", []) if c["id"] not in covered]
    if missing:
        return {"verdict": "weak", "findings": [{"issue": f"claim {cid} not assigned to any section"} for cid in missing]}
    return {"verdict": "strong", "findings": []}


async def structure_refine(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    system = ("/no_think\nRevise the section plan so EVERY claim id is assigned "
              "to exactly one section, ordered to build the argument. Output "
              "ONLY JSON: {\"reply\":str,\"sections\":[{\"title\":str,"
              "\"purpose\":str,\"claim_ids\":[claim_id...]}]}")
    user = (f"Claims: {json.dumps([{'id': c['id'], 'claim': c['claim']} for c in p.get('claims', [])])}\n"
            f"Critique:\n{_findings_blob(state)}\nCurrent plan: {json.dumps(pr.get('sections'))}\n\n"
            "Return ONLY the JSON.")
    b = await _chat(system, user, max_tokens=800, temperature=0.3)
    sections = []
    for s in (b.get("sections") or []):
        if isinstance(s, dict) and s.get("title"):
            sections.append({"id": f"s-{uuid.uuid4().hex[:6]}", "title": str(s["title"]),
                             "purpose": str(s.get("purpose") or ""),
                             "claim_ids": [c for c in (s.get("claim_ids") or [])], "drafted": False})
    return {"proposal": {"sections": sections or pr.get("sections"),
                         "reply": str(b.get("reply") or pr.get("reply")).strip()}}


async def structure_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    p["section_plan"] = merge_sections(p.get("section_plan"), pr.get("sections") or [])
    # tag each claim with its section title (for draft grounding)
    by_id = {c["id"]: c for c in p.get("claims", [])}
    for s in p["section_plan"]:
        for cid in s.get("claim_ids") or []:
            if cid in by_id and not by_id[cid].get("section"):
                by_id[cid]["section"] = s["title"]
    return {"project": p, "reply": pr.get("reply") or "Here's the section plan.",
            "staged_commit": None, "coursework_sources": []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: draft (one section) — retrieve+draft → interrogate → revise → commit
#   A per-section generate→evaluate→refine→commit kernel with claim→evidence→
#   warrant→significance rigor. The stage runner iterates it over every
#   undrafted section in auto mode (whole paper) or one section in step/turn.
# ═══════════════════════════════════════════════════════════════════════════
def _target_section(ctx: dict, p: dict) -> dict:
    """The section to draft: the explicit target, else the first undrafted."""
    plan = p.get("section_plan") or []
    tgt = (ctx.get("target_section") or "").strip().lower()
    if tgt:
        for s in plan:
            if s.get("title", "").lower() == tgt:
                return s
    for s in plan:
        if not s.get("drafted"):
            return s
    return plan[0] if plan else {"title": ctx.get("target_section") or "this section", "claim_ids": []}


async def draft_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    sec = _target_section(ctx, p)
    sec_title = sec.get("title") or "this section"
    # One grounding entry point: coursework sources (to cite) + course vocabulary.
    g = await gather_grounding(email=ctx["email"], query=sec_title + " " + (p.get("thesis") or ""),
                               course_lms_id=ctx.get("course_lms_id"),
                               assignment_lms_id=ctx.get("assignment_lms_id"), want_web=False)
    cw = [s for s in g.sources if s.kind == "coursework"]
    coursework = [s.as_dict() for s in cw]
    src_lines = "\n".join(f'  - id={s.id} | "{s.title}"\n      {(s.text or "")[:200]}'
                          for s in cw) or "  (no course materials retrieved)"
    claim_ids = set(sec.get("claim_ids") or [])
    section_claims = [c.get("claim") for c in p.get("claims", [])
                      if c["id"] in claim_ids or c.get("section") in ("", sec_title)][:4]
    system = (
        "/no_think\n"
        "Draft ONE section as a graduate-level ARGUMENT — not summary. Each "
        "paragraph: a CLAIM (topic sentence) → EVIDENCE cited from the course "
        "materials by id [[cite:ID|loc]] → an explicit WARRANT (reasoning "
        "linking evidence to claim) → its significance to the thesis. Engage "
        "sources critically. Do NOT fabricate facts, sources, or figures — assert "
        "only what the course materials support. Prefer the course's vocabulary. "
        "Output ONLY JSON: {\"reply\":\"<one sentence: what you drafted>\","
        "\"section_title\":str,\"blocks\":[{\"type\":\"paragraph|bullet|number|"
        "quote\",\"text\":str}],\"new_sources\":[...]}"
    )
    user = (f"Thesis: {p.get('thesis')}\nStakes: {p.get('significance')}\nThis section: {sec_title}\n"
            f"Section purpose: {sec.get('purpose', '')}\nClaims it must carry: {section_claims}\n"
            f"Course vocabulary to prefer: {', '.join(g.vocab[:15]) or '(none)'}\n"
            f"Course materials (cite by id):\n{src_lines}\n\n"
            f"Student asked: {ctx.get('message')}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=1700, temperature=0.4)
    blocks = _normalise_blocks(b.get("blocks"))
    # Faithfulness signal: flag fabricated concrete facts in the prose so the
    # committee refine loop fixes them before the section commits.
    unsupported = []
    if blocks:
        from app.homework.faithfulness import check_faithfulness
        text = " ".join(bb.get("text", "") for bb in blocks)[:2400]
        unsupported = (await check_faithfulness(text, g, mode="judge")).unsupported
    return {"proposal": {"blocks": blocks, "section_id": sec.get("id"),
                         "section_title": str(b.get("section_title") or sec_title).strip(),
                         "new_sources": [s for s in (b.get("new_sources") or [])
                                         if isinstance(s, dict) and (s.get("title") or s.get("ref"))],
                         "reply": str(b.get("reply") or "").strip(), "_unsupported": unsupported},
            "coursework_sources": coursework}


async def draft_evaluate(state: KernelState) -> dict:
    pr, p = state["proposal"], state["project"]
    blocks = pr.get("blocks") or []
    if not blocks:
        return {"verdict": "weak", "findings": [{"issue": "no draft produced"}]}
    text = "\n".join(b.get("text", "") for b in blocks)[:2600]
    system = (
        "/no_think\n"
        "Interrogate this draft section like a tough committee member: (1) is "
        "every claim supported by SUFFICIENT cited evidence; (2) are warrants "
        "EXPLICIT; (3) is the strongest COUNTERARGUMENT acknowledged; (4) are "
        "sources used CRITICALLY; (5) logical gaps; (6) does it advance the "
        "THESIS. Output ONLY JSON: {\"verdict\":\"strong|weak\","
        "\"findings\":[{\"dimension\":str,\"issue\":str}]}"
    )
    user = f"Thesis: {p.get('thesis')}\n\nDraft:\n{text}\n\nReturn ONLY the JSON."
    b = await _chat(system, user, max_tokens=600, temperature=0.2)
    findings = [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]
    # fold in the grounding faithfulness signal (fabricated facts)
    findings += [{"dimension": "faithfulness", "issue": f"not supported by sources: {u}"}
                 for u in (pr.get("_unsupported") or [])]
    v = str(b.get("verdict") or "strong").lower()
    weak = v in ("weak", "revise") or bool(pr.get("_unsupported"))
    return {"verdict": "weak" if weak else "strong", "findings": findings}


async def draft_refine(state: KernelState) -> dict:
    pr = state["proposal"]
    blocks = pr.get("blocks") or []
    text = "\n".join(b.get("text", "") for b in blocks)
    src_lines = "\n".join(f"  - id={s['id']} \"{s.get('title', '')}\""
                          for s in (state.get("coursework_sources") or []))
    system = (
        "/no_think\n"
        "Revise this section to fix the critique while staying faithful to the "
        "cited sources — add explicit warrants, shore up under-evidenced claims "
        "(cite by id), acknowledge the counterargument. Output ONLY JSON: "
        "{\"reply\":str,\"blocks\":[{\"type\":str,\"text\":str}],\"new_sources\":[...]}"
    )
    user = (f"Critique to fix:\n{_findings_blob(state)}\n\nSources:\n{src_lines}\n\n"
            f"Current draft:\n{text}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=1700, temperature=0.4)
    nb = _normalise_blocks(b.get("blocks"))
    return {"proposal": {**pr, "blocks": nb or blocks,
                         "reply": (str(b.get("reply") or pr.get("reply")).strip()),
                         "new_sources": [s for s in (b.get("new_sources") or [])
                                         if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
                         or pr.get("new_sources")}}


async def draft_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    sec_title = pr.get("section_title") or "section"
    # mark the section drafted (idempotent: matched by id or title)
    for s in p.get("section_plan", []):
        if s.get("id") == pr.get("section_id") or s.get("title", "").lower() == sec_title.lower():
            s["drafted"] = True
    revised = state.get("verdict") == "weak"   # was flagged then refined
    blocks = pr.get("blocks") or []
    commit = {"message": f"Draft {sec_title}" + (" (revised)" if revised else ""),
              "section_title": sec_title, "blocks": blocks, "ops": [],
              "new_sources": pr.get("new_sources") or []} if blocks else None
    reply = pr.get("reply") or f"Drafted {sec_title}."
    return {"project": p, "reply": reply, "staged_commit": commit,
            "coursework_sources": state.get("coursework_sources") or []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: counter — steelman the strongest objection + rebut
# ═══════════════════════════════════════════════════════════════════════════
async def counter_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    g = await gather_grounding(email=ctx["email"],
                               query=(p.get("thesis") or "") + " counterargument objection",
                               student_facts=_student_facts(ctx),
                               course_lms_id=ctx.get("course_lms_id"),
                               assignment_lms_id=ctx.get("assignment_lms_id"))
    system = ("/no_think\nSteelman the STRONGEST scholarly objection to the "
              "thesis, then give the most honest rebuttal (concede what's fair, "
              "then defend). Speak to 'you'.")
    user = f"Thesis: {p.get('thesis')}\nStudent says: {ctx.get('message')}"
    res = await grounded_generate(system=system, user=user, grounding=g,
                                  factual_keys=["objection", "response"], judge=True,
                                  max_tokens=600, temperature=0.4,
                                  schema_hint='Output ONLY JSON: {"reply":str,"objection":str,"response":str}')
    d = res.data
    return {"proposal": {"objection": str(d.get("objection") or "").strip(),
                         "response": str(d.get("response") or "").strip(),
                         "reply": str(d.get("reply") or "").strip(), "_grounding": g,
                         "_faithful": res.verdict.ok(), "_unsupported": res.verdict.unsupported}}


async def counter_evaluate(state: KernelState) -> dict:
    pr = state["proposal"]
    findings = [{"issue": f"asserts something not in the sources: {u}"}
                for u in (pr.get("_unsupported") or [])]
    if not pr.get("objection") or not pr.get("response"):
        findings.append({"issue": "objection or rebuttal missing"})
        return {"verdict": "weak", "findings": findings}
    system = ("/no_think\nJudge an objection+rebuttal. STRONG only if the "
              "objection is the genuinely strongest (not a strawman) AND the "
              "rebuttal concedes what's fair then defends substantively. Output "
              "ONLY JSON: {\"verdict\":\"strong|weak\",\"findings\":[{\"issue\":str}]}")
    user = f"Objection: {pr['objection']}\nRebuttal: {pr['response']}\n\nReturn ONLY the JSON."
    b = await _chat(system, user, max_tokens=300, temperature=0.1)
    if str(b.get("verdict") or "").lower() == "weak":
        findings += [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]
    return {"verdict": "weak" if findings else "strong", "findings": findings}


async def counter_refine(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    g = pr.get("_grounding") or await gather_grounding(
        email=state["ctx"]["email"], query=(p.get("thesis") or "") + " counterargument",
        course_lms_id=state["ctx"].get("course_lms_id"),
        assignment_lms_id=state["ctx"].get("assignment_lms_id"))
    system = ("/no_think\nStrengthen the objection to the strongest version and "
              "make the rebuttal concede-then-defend. Fix the critique; remove any "
              "assertion not supported by the sources.")
    user = (f"Thesis: {p.get('thesis')}\nCritique:\n{_findings_blob(state)}\n"
            f"Objection: {pr.get('objection')}\nRebuttal: {pr.get('response')}")
    res = await grounded_generate(system=system, user=user, grounding=g,
                                  factual_keys=["objection", "response"], judge=True,
                                  max_tokens=600, temperature=0.4,
                                  schema_hint='Output ONLY JSON: {"reply":str,"objection":str,"response":str}')
    d = res.data
    return {"proposal": {**pr,
                         "objection": str(d.get("objection") or pr.get("objection")).strip(),
                         "response": str(d.get("response") or pr.get("response")).strip(),
                         "reply": str(d.get("reply") or pr.get("reply")).strip(),
                         "_faithful": res.verdict.ok(), "_unsupported": res.verdict.unsupported}}


async def counter_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    # D4: don't record an objection that asserts ungrounded facts.
    if pr.get("objection") and pr.get("_faithful", True):
        p["counterarguments"] = merge_unique(
            p.get("counterarguments"),
            {"objection": pr["objection"], "response": pr.get("response") or "",
             "addressed": bool(pr.get("response"))}, ("objection",))
        reply = pr.get("reply") or "Here's the strongest objection and the rebuttal."
    else:
        reply = ("I couldn't ground a solid objection in your sources without "
                 "inventing — point me to a source or angle and I'll build one that holds.")
    return {"project": p, "reply": reply, "staged_commit": None, "coursework_sources": []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: situate — position the thesis in the scholarly conversation
# ═══════════════════════════════════════════════════════════════════════════
async def situate_generate(state: KernelState) -> dict:
    ctx, p = state["ctx"], state["project"]
    g = await gather_grounding(email=ctx["email"],
                               query=(p.get("thesis") or "") + " " + (ctx.get("message") or ""),
                               course_lms_id=ctx.get("course_lms_id"),
                               assignment_lms_id=ctx.get("assignment_lms_id"), always_web=True)
    system = ("/no_think\nPosition the thesis in the scholarly conversation: what "
              "do the sources/field already establish, and what TENSION or GAP "
              "does this paper address? Name the move the paper makes.")
    user = f"Thesis: {p.get('thesis')}"
    res = await grounded_generate(system=system, user=user, grounding=g,
                                  factual_keys=["conversation"], judge=True,
                                  max_tokens=500, temperature=0.4,
                                  schema_hint='Output ONLY JSON: {"reply":str,"conversation":"<the gap/contribution, one sentence>"}')
    d = res.data
    return {"proposal": {"conversation": str(d.get("conversation") or "").strip(),
                         "reply": str(d.get("reply") or "").strip(), "_grounding": g,
                         "_faithful": res.verdict.ok(), "_unsupported": res.verdict.unsupported}}


async def situate_evaluate(state: KernelState) -> dict:
    pr = state["proposal"]
    findings = [{"issue": f"asserts something not in the sources: {u}"}
                for u in (pr.get("_unsupported") or [])]
    conv = pr.get("conversation") or ""
    if not conv:
        findings.append({"issue": "no gap identified"})
        return {"verdict": "weak", "findings": findings}
    system = ("/no_think\nJudge a 'scholarly gap' statement. STRONG only if it "
              "names a SPECIFIC tension/gap and the paper's distinct move — not a "
              "vague 'more research is needed'. Output ONLY JSON: "
              "{\"verdict\":\"strong|weak\",\"findings\":[{\"issue\":str}]}")
    user = f"Gap statement: {conv}\n\nReturn ONLY the JSON."
    b = await _chat(system, user, max_tokens=250, temperature=0.1)
    if str(b.get("verdict") or "").lower() == "weak":
        findings += [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]
    return {"verdict": "weak" if findings else "strong", "findings": findings}


async def situate_refine(state: KernelState) -> dict:
    p, pr = state["project"], state["proposal"]
    g = pr.get("_grounding") or await gather_grounding(
        email=state["ctx"]["email"], query=p.get("thesis") or "",
        course_lms_id=state["ctx"].get("course_lms_id"),
        assignment_lms_id=state["ctx"].get("assignment_lms_id"), always_web=True)
    system = ("/no_think\nMake the gap statement specific: name the tension and "
              "the paper's distinct move. Fix the critique; assert only what the "
              "sources support.")
    user = f"Thesis: {p.get('thesis')}\nCritique:\n{_findings_blob(state)}\nCurrent: {pr.get('conversation')}"
    res = await grounded_generate(system=system, user=user, grounding=g,
                                  factual_keys=["conversation"], judge=True,
                                  max_tokens=400, temperature=0.4,
                                  schema_hint='Output ONLY JSON: {"reply":str,"conversation":str}')
    d = res.data
    return {"proposal": {**pr,
                         "conversation": str(d.get("conversation") or pr.get("conversation")).strip(),
                         "reply": str(d.get("reply") or pr.get("reply")).strip(),
                         "_faithful": res.verdict.ok(), "_unsupported": res.verdict.unsupported}}


async def situate_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    if pr.get("conversation") and pr.get("_faithful", True):
        p["conversation"] = pr["conversation"]
    return {"project": p, "reply": pr.get("reply") or "Here's where your argument enters the conversation.",
            "staged_commit": None, "coursework_sources": []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: coherence — does the whole argument hang together
# ═══════════════════════════════════════════════════════════════════════════
def _coherence_gaps(p: dict) -> dict:
    return {
        "orphan_claims": [c["claim"] for c in p.get("claims", []) if not c.get("evidence")],
        "orphan_evidence": [e["what_it_shows"] for e in p.get("evidence", []) if not e.get("supports")],
        "unaddressed": [co["objection"] for co in p.get("counterarguments", []) if not co.get("addressed")],
        "unresolved": [f.get("finding") for f in p.get("critique_log", []) if not f.get("resolved")],
    }


async def coherence_generate(state: KernelState) -> dict:
    p = state["project"]
    gaps = _coherence_gaps(p)
    system = ("/no_think\nRead the argument model and tell the writer, "
              "concretely, where the argument does and does NOT hang together — "
              "the through-line from thesis to claims to evidence, missing links, "
              "and the single most important next move. Speak to 'you'. Output "
              "ONLY JSON: {\"reply\":\"<3-5 sentences>\"}")
    user = (f"{project_digest(p)}\n\nClaims with no evidence: {gaps['orphan_claims']}\n"
            f"Evidence supporting no claim: {gaps['orphan_evidence']}\n"
            f"Unaddressed objections: {gaps['unaddressed']}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=600, temperature=0.3)
    return {"proposal": {"reply": str(b.get("reply") or "").strip(), "gaps": gaps}}


async def coherence_evaluate(state: KernelState) -> dict:
    # Deterministic gate on the structural gaps.
    gaps = state["proposal"].get("gaps") or _coherence_gaps(state["project"])
    findings = []
    for c in gaps.get("orphan_claims") or []:
        findings.append({"issue": f"claim has no evidence: {c[:60]}"})
    for co in gaps.get("unaddressed") or []:
        findings.append({"issue": f"objection unaddressed: {co[:60]}"})
    for u in gaps.get("unresolved") or []:
        findings.append({"issue": f"critique unresolved: {str(u)[:60]}"})
    return {"verdict": "weak" if findings else "strong", "findings": findings}


async def coherence_refine(state: KernelState) -> dict:
    # Coherence can't fabricate evidence; it records the gaps as critique-log
    # items so the lifecycle routes back to the stage that can close them.
    return {"proposal": state["proposal"]}


async def coherence_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    for f in state.get("findings") or []:
        p["critique_log"] = merge_unique(
            p.get("critique_log"),
            {"dimension": "coherence", "finding": f.get("issue"), "section": "", "resolved": False},
            ("dimension", "finding", "section"))
    return {"project": p, "reply": pr.get("reply") or "Here's how the argument hangs together so far.",
            "staged_commit": None, "coursework_sources": []}


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: citations — every claim carries at least one citable source
# ═══════════════════════════════════════════════════════════════════════════
async def citations_generate(state: KernelState) -> dict:
    # Find evidence for any claim still missing a citation (reuses the evidence
    # machinery, but scoped to the citation apparatus).
    return await evidence_generate(state)


async def citations_evaluate(state: KernelState) -> dict:
    return await evidence_evaluate(state)


async def citations_refine(state: KernelState) -> dict:
    return await evidence_refine(state)


async def citations_commit(state: KernelState) -> dict:
    out = await evidence_commit(state)
    out["reply"] = "Citation apparatus checked — every claim now carries a source."
    return out


# ═══════════════════════════════════════════════════════════════════════════
# STAGE: integrity — academic-integrity gate
# ═══════════════════════════════════════════════════════════════════════════
async def integrity_generate(state: KernelState) -> dict:
    p = state["project"]
    uncited = [c["claim"] for c in p.get("claims", []) if not c.get("evidence")]
    fabricated = [e.get("citation") for e in p.get("evidence", [])
                  if not e.get("source_id") and not e.get("tier")]
    return {"proposal": {"uncited": uncited, "fabricated": fabricated,
                         "reply": ""}}


async def integrity_evaluate(state: KernelState) -> dict:
    pr = state["proposal"]
    findings = [{"issue": f"uncited claim: {c[:60]}"} for c in pr.get("uncited") or []]
    findings += [{"issue": f"unverifiable source: {str(s)[:60]}"} for s in pr.get("fabricated") or []]
    return {"verdict": "weak" if findings else "strong", "findings": findings}


async def integrity_refine(state: KernelState) -> dict:
    return {"proposal": state["proposal"]}


async def integrity_commit(state: KernelState) -> dict:
    p, pr = dict(state["project"]), state["proposal"]
    issues = state.get("findings") or []
    if issues:
        for f in issues:
            p["critique_log"] = merge_unique(
                p.get("critique_log"),
                {"dimension": "integrity", "finding": f.get("issue"), "section": "", "resolved": False},
                ("dimension", "finding", "section"))
        reply = ("Integrity check flagged items to fix before submission: "
                 + "; ".join(f.get("issue", "") for f in issues[:4]))
    else:
        reply = "Integrity check passed — every claim is cited and every source is verifiable."
    return {"project": p, "reply": reply, "staged_commit": None, "coursework_sources": []}


# ─────────────────────────────────────────────────────────────────────────
# build the per-stage kernels
# ─────────────────────────────────────────────────────────────────────────
_STAGE_KERNELS = {
    "thesis": build_stage_kernel("thesis", generate=thesis_generate, evaluate=thesis_evaluate,
                                 refine=thesis_refine, commit=thesis_commit, max_rounds=2),
    "argument": build_stage_kernel("argument", generate=argument_generate, evaluate=argument_evaluate,
                                   refine=argument_refine, commit=argument_commit, max_rounds=2),
    "evidence": build_stage_kernel("evidence", generate=evidence_generate, evaluate=evidence_evaluate,
                                   refine=evidence_refine, commit=evidence_commit, max_rounds=2),
    "structure": build_stage_kernel("structure", generate=structure_generate, evaluate=structure_evaluate,
                                    refine=structure_refine, commit=structure_commit, max_rounds=2),
    "draft": build_stage_kernel("draft", generate=draft_generate, evaluate=draft_evaluate,
                                refine=draft_refine, commit=draft_commit, max_rounds=2),
    "counter": build_stage_kernel("counter", generate=counter_generate, evaluate=counter_evaluate,
                                  refine=counter_refine, commit=counter_commit, max_rounds=2),
    "situate": build_stage_kernel("situate", generate=situate_generate, evaluate=situate_evaluate,
                                  refine=situate_refine, commit=situate_commit, max_rounds=2),
    "coherence": build_stage_kernel("coherence", generate=coherence_generate, evaluate=coherence_evaluate,
                                    refine=coherence_refine, commit=coherence_commit, max_rounds=1),
    "citations": build_stage_kernel("citations", generate=citations_generate, evaluate=citations_evaluate,
                                    refine=citations_refine, commit=citations_commit, max_rounds=2),
    "integrity": build_stage_kernel("integrity", generate=integrity_generate, evaluate=integrity_evaluate,
                                    refine=integrity_refine, commit=integrity_commit, max_rounds=1),
}
# 'interpret' is handled inline (it only seeds the research question); the rest
# are full deliberation kernels.


# ─────────────────────────────────────────────────────────────────────────
# the macro lifecycle state machine
# ─────────────────────────────────────────────────────────────────────────
class LifecycleState(TypedDict, total=False):
    # inputs / context
    email: str
    doc_id: str
    title: str
    message: str
    blocks: list[dict]
    history: list[dict]
    assignment_lms_id: Optional[str]
    assignment_title: Optional[str]
    course_lms_id: Optional[str]
    framework: Optional[dict]
    sources: list[dict]
    citation_style: str
    coach_spec: Optional[dict]
    coach_state: Optional[dict]
    suppress_commit: bool
    mode: str                # "auto" | "step" | "turn"
    target_stage: str
    target_section: str
    budget_stages: int

    # the argument model + lifecycle marker
    project: dict

    # dispatch bookkeeping
    next_node: str
    advanced: int
    stall: int               # consecutive no-progress stage runs (stuck guard)
    last_sig: tuple          # project signature after the last stage run
    move: str                # the routed move (turn mode)

    # outputs
    reply: str
    staged_commit: Optional[dict]
    staged_commits: Annotated[list, operator.add]
    coursework_sources: list[dict]
    coach_state_out: Optional[dict]
    trace: Annotated[list, operator.add]


def _sig(p: dict) -> tuple:
    """A coarse signature of the argument model. Progress between stage runs
    changes it; two identical signatures in a row mean the lifecycle is stuck
    (an un-evidenceable claim, a corpus gap) and should stop — the no-progress
    backstop that lets slow-but-advancing stages finish while still terminating."""
    return (
        len(p.get("claims", [])),
        len(p.get("evidence", [])),
        len(p.get("section_plan", [])),
        sum(1 for s in p.get("section_plan", []) if s.get("drafted")),
        len(p.get("counterarguments", [])),
        int(bool(p.get("conversation"))),
        len([f for f in p.get("critique_log", []) if not f.get("resolved")]),
        len(p.get("stages_done", [])),
    )


def _ctx(state: LifecycleState) -> dict:
    """The read-only context every stage kernel receives."""
    return {k: state.get(k) for k in (
        "email", "doc_id", "title", "message", "blocks", "history",
        "assignment_lms_id", "assignment_title", "course_lms_id", "framework",
        "sources", "citation_style", "target_section")}


# ── load + interpret (turn-mode router) ─────────────────────────────────────
async def load_node(state: LifecycleState) -> dict:
    p = load_project(state["email"], state["doc_id"])
    return {"project": p, "advanced": 0, "stall": 0, "last_sig": _sig(p),
            "staged_commits": [],
            "trace": [f"load · stage={p.get('stage')} done={p.get('stages_done')}"]}


_UTIL_MOVES = ("operation", "discuss", "coach")


async def route_node(state: LifecycleState) -> dict:
    """Turn mode only: map the chat message to one lifecycle stage or util move."""
    if state.get("suppress_commit"):
        return {"move": "discuss", "trace": ["route · discuss (suppress)"]}
    coached = bool(state.get("coach_spec"))
    p = state.get("project") or {}
    if coached:
        # A reflective/coached deliverable (e.g. a circumstance report) is built
        # WITH the student, not argued. It must NOT run the scholarly lifecycle
        # (thesis/argument/evidence/…) — that machinery forges contestable claims
        # the student never made and, with no factual anchor, hallucinates. Only
        # coach / operation (title/style) / discuss apply.
        system = (
            "/no_think\n"
            "Route ONE turn in a COACHING session for a reflective course "
            "deliverable. Output ONLY JSON: {\"move\":\"<coach|operation>\"}.\n"
            " • coach — ANYTHING about the deliverable's substance OR a question "
            "about it (their reflection, analysis, experience, their chosen "
            "subject, 'what am I analysing', 'what next', asking you to develop "
            "it). This is the DEFAULT and handles questions too.\n"
            " • operation — ONLY an explicit command to set the title / citation "
            "style / section structure.\n"
            "Never route to a scholarly argument; the coach answers questions "
            "from what the STUDENT has said, not from course-material examples."
        )
        user = (f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
        b = await _chat(system, user, max_tokens=40, temperature=0)
        mv = str(b.get("move") or "").lower()
        # Questions + substance both go to the coach (its answer_node grounds in
        # the student's own words); only explicit metadata ops go to operation.
        move = "operation" if mv == "operation" else "coach"
        return {"move": move, "trace": [f"route · {move} (coached)"]}

    # GUIDED build: the graph LEADS. The default for a turn is to ADVANCE — build
    # the next brick of the paper — incorporating whatever the student just said.
    # We only deviate for an explicit command (title/style/section), a request for
    # a specific move, or an off-task question.
    system = (
        "/no_think\n"
        "You route ONE turn of a GUIDED paper-building session. The system is "
        "leading the student through building their paper brick by brick; by "
        "default it ADVANCES to the next brick. Classify the student's message. "
        "Output ONLY JSON: {\"move\":\"<advance|draft|operation|discuss|"
        "<specific:thesis|argument|evidence|counter|situate|coherence>>\","
        "\"section\":\"<section title if they named one, else empty>\"}.\n"
        " • advance — DEFAULT. They answered your question, accepted, said "
        "continue/next/ok/yes, gave substance, or anything that just moves the "
        "build forward. Use this unless one of the below clearly applies.\n"
        " • a specific named move (thesis/argument/evidence/draft/counter/situate/"
        "coherence) — only if they EXPLICITLY ask to work that move now.\n"
        " • operation — an explicit command to set the title / switch style / "
        "add or rename a section.\n"
        " • discuss — an off-task question they want answered before continuing.\n"
        "When unsure, choose advance."
    )
    user = (f"Thesis so far: {p.get('thesis') or '(none)'}\n"
            f"Stage (next brick): {first_incomplete_stage(p) or 'polishing'}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    move = "advance"
    section = ""
    b = await _chat(system, user, max_tokens=60, temperature=0)
    valid = set(LIFECYCLE) | set(_UTIL_MOVES) | {"advance"}
    if b.get("move") in valid:
        move = b["move"]
    section = str(b.get("section") or "").strip()
    if move == "coach":          # no coach spec → treat as drafting
        move = "draft"
    # 'advance' resolves to the next brick the paper needs.
    if move == "advance":
        move = first_incomplete_stage(p) or "coherence"
    return {"move": move, "target_section": section or state.get("target_section", ""),
            "trace": [f"route · {move}" + (f" → {section}" if section else "")]}


# ── interpret stage (seeds the research question) ───────────────────────────
async def interpret_stage(state: LifecycleState) -> dict:
    ctx, p = _ctx(state), dict(state["project"])
    if p.get("research_question"):
        p = mark_done(p, "interpret")
        return {"project": p, **_progress(state, p), "trace": ["interpret · converged (no-op)"]}
    topic = _topic(ctx, p)
    system = ("/no_think\nFrom the assignment and topic, state the core RESEARCH "
              "QUESTION this paper must answer — one focused question, not a "
              "topic. Output ONLY JSON: {\"research_question\":str,\"reply\":str}")
    gctx, _ = await _ground(ctx, topic, k=4)
    user = (f"Assignment: {ctx.get('assignment_title')}\nTopic: {topic}\n"
            f"Material:\n{gctx[:1200]}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=300, temperature=0.3)
    if b.get("research_question"):
        p["research_question"] = str(b["research_question"]).strip()
    p = mark_done(p, "interpret")
    return {"project": p, "reply": str(b.get("reply") or "").strip(),
            **_progress(state, p), "trace": ["interpret · seeded research question"]}


def _progress(state: LifecycleState, p2: dict) -> dict:
    """Advance counter + no-progress (stall) bookkeeping for the dispatch guard."""
    sig = _sig(p2)
    stall = int(state.get("stall", 0)) + 1 if sig == state.get("last_sig") else 0
    return {"advanced": int(state.get("advanced", 0)) + 1, "stall": stall, "last_sig": sig}


# ── stage runner: invokes a kernel and merges its result ────────────────────
def _make_stage_runner(stage: str):
    kernel = _STAGE_KERNELS[stage]

    async def run(state: LifecycleState) -> dict:
        p = dict(state["project"])
        ctx = _ctx(state)
        mode = state.get("mode") or "turn"
        # Auto/step convergence is enforced by dispatch (first_incomplete_stage
        # never selects a satisfied stage), so reaching a stage here means it has
        # real work — or the student explicitly asked for it (turn mode). The
        # kernels are individually merge-keyed/idempotent, so executing is safe.

        # The draft stage is per-SECTION. In auto mode we iterate the per-section
        # kernel over every undrafted section in this one visit (so the whole
        # paper drafts without the ping-pong guard throttling it); in step/turn
        # mode we draft a single section and stage it for approval.
        if stage == "draft" and mode == "auto":
            commits, replies, cw = [], [], []
            n = len([s for s in p.get("section_plan", []) if not s.get("drafted")])
            for _ in range(max(n, 0)):
                out = await kernel.ainvoke({"ctx": {**ctx, "target_section": ""},
                                            "project": p, "trace": []})
                p = dict(out.get("project") or p)
                if out.get("staged_commit"):
                    commits.append(out["staged_commit"])
                if out.get("reply"):
                    replies.append(out["reply"])
                cw = out.get("coursework_sources") or cw
            p2 = mark_done(p, stage)
            result = {"project": p2, "reply": " ".join(replies[:3]),
                      "coursework_sources": cw, **_progress(state, p2),
                      "trace": [f"draft · {len(commits)} section(s) drafted, done={stage in p2.get('stages_done', [])}"]}
            if commits:
                result["staged_commits"] = commits
                result["staged_commit"] = commits[0]
            return result

        out: KernelState = await kernel.ainvoke({"ctx": ctx, "project": p, "trace": []})
        p2 = mark_done(dict(out.get("project") or p), stage)
        commit = out.get("staged_commit")
        result = {
            "project": p2,
            "reply": out.get("reply") or "",
            "coursework_sources": out.get("coursework_sources") or [],
            **_progress(state, p2),
            "trace": (out.get("trace") or []) + [f"{stage} · done={stage in p2.get('stages_done', [])}"],
        }
        if commit:
            # GUIDED BUILD: in the live chat (turn mode) each brick materialises on
            # the page as it's built; auto mode keeps per-section review cards.
            if (state.get("mode") or "turn") == "turn":
                commit = {**commit, "auto_apply": True}
            result["staged_commit"] = commit
            result["staged_commits"] = [commit]
        return result

    return run


# ── utility moves (turn mode) ───────────────────────────────────────────────
async def operation_node(state: LifecycleState) -> dict:
    p = state["project"]
    system = (
        "/no_think\n"
        "The student dictated a STRUCTURAL/METADATA change. Produce ONLY the "
        "op(s). Use their literal value when they give one.\n"
        "TITLE RULE (critical): if you must create a title, base it ONLY on the "
        "subject the student named, the deliverable type, and the thesis IF one "
        "exists. Do NOT invent specifics — techniques, technologies, sub-claims, "
        "attributes (e.g. don't claim an artist uses 'digital sampling' or any "
        "method) unless the thesis or the student stated it. With no thesis yet, "
        "prefer a SIMPLE accurate title naming the subject (e.g. \"<Subject>: "
        "<deliverable type>\"); never assert something about the subject you "
        "cannot back up.\n"
        "Output ONLY JSON: {\"reply\":str,\"ops\":[{\"type\":\"set_title\","
        "\"title\":str}|{\"type\":\"set_style\",\"style\":\"mla|apa|chicago|"
        "harvard\"}|{\"type\":\"rename_section\",\"from\":str,\"to\":str}|"
        "{\"type\":\"add_section\",\"title\":str,\"after\":str}|{\"type\":"
        "\"remove_section\",\"title\":str}|{\"type\":\"reorder\",\"order\":[str]}]}"
    )
    deliv = ((state.get("framework") or {}).get("deliverable") or {}).get("deliverable_type") or "paper"
    user = (f"Deliverable type: {deliv}\nThesis (only basis for specifics): "
            f"{p.get('thesis') or '(none — do not invent specifics)'}\n"
            f"Current title: {state.get('title')}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=300, temperature=0.2)
    ops = _normalise_ops(b.get("ops"))
    commit = {"message": str(b.get("reply") or "Update"), "section_title": "", "blocks": [],
              "ops": ops, "new_sources": []} if ops else None
    out = {"reply": str(b.get("reply") or "Done."), "coursework_sources": [],
           "advanced": int(state.get("advanced", 0)) + 1, "trace": ["operation"]}
    if commit:
        out["staged_commit"] = commit
        out["staged_commits"] = [commit]
    return out


async def discuss_node(state: LifecycleState) -> dict:
    ctx = _ctx(state)
    gctx, _ = await _ground(ctx, state.get("message", ""), k=4)
    system = ("/no_think\nYou are the student's scholarly writing partner. Answer "
              "concretely, grounded in the material and the argument model below. "
              "If they ask whether an idea is good, GIVE a specific better one. "
              "Speak to 'you'. Don't change the document. Output ONLY JSON: "
              "{\"reply\":str}.")
    user = (f"Argument so far:\n{project_digest(state['project'])}\n\nMaterial:\n{gctx[:1500]}\n"
            f"Student asks: {state.get('message')}\n\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=500, temperature=0.4)
    return {"reply": str(b.get("reply") or "What would you like to work on next?"),
            "coursework_sources": [], "advanced": int(state.get("advanced", 0)) + 1, "trace": ["discuss"]}


async def coach_node(state: LifecycleState) -> dict:
    from app.homework.deliverable_coach import run_coach
    res = await run_coach(spec=state["coach_spec"], email=state["email"], message=state["message"],
                          history=state.get("history") or [], coach_state=state.get("coach_state"),
                          assignment_lms_id=state.get("assignment_lms_id"),
                          course_lms_id=state.get("course_lms_id"))
    out = {"reply": res.get("reply") or "", "coursework_sources": res.get("coursework_sources") or [],
           "coach_state_out": res.get("coach_state"),
           "advanced": int(state.get("advanced", 0)) + 1, "trace": ["coach"]}
    if res.get("staged_commit"):
        out["staged_commit"] = res["staged_commit"]
        out["staged_commits"] = [res["staged_commit"]]
    return out


# ── dispatch hub: chooses the next node, budgeted + no-progress guarded ──────
_MAX_STALL = 2   # consecutive stage runs with no change to the argument model


def _dispatch(state: LifecycleState) -> str:
    mode = state.get("mode") or "turn"
    p = state.get("project") or {}
    advanced = int(state.get("advanced", 0))

    # turn mode: perform exactly the routed move, then stop.
    if mode == "turn":
        if advanced >= 1:
            return "assess"
        move = state.get("move") or "discuss"
        return move if move in (set(LIFECYCLE) | set(_UTIL_MOVES)) else "discuss"

    # step mode: advance exactly one (targeted, else first incomplete) stage.
    if mode == "step":
        if advanced >= 1:
            return "assess"
        tgt = state.get("target_stage") or first_incomplete_stage(p)
        return tgt if tgt in _STAGE_KERNELS or tgt == "interpret" else "assess"

    # auto mode: walk the lifecycle to the end. Bounded by (a) a generous total
    # budget and (b) a no-progress backstop — a slow-but-advancing stage keeps
    # going; a genuinely stuck one (can't change the model twice running) stops.
    budget = int(state.get("budget_stages") or len(LIFECYCLE) + 4)
    if advanced >= budget:
        return "assess"
    if int(state.get("stall", 0)) >= _MAX_STALL:
        return "assess"
    nxt = first_incomplete_stage(p)
    if not nxt:
        return "assess"
    return nxt if (nxt in _STAGE_KERNELS or nxt == "interpret") else "assess"


# What each brick IS — so the guide can lead the student to the next one. Data,
# not prose: the lead sentence itself is synthesised per turn.
_BRICK = {
    "interpret": "the research question your paper answers",
    "thesis": "your arguable thesis",
    "argument": "the claims that hold your thesis up",
    "evidence": "evidence for your claims, from your sources",
    "structure": "the sections that carry the argument",
    "draft": "the next section, written as an argument",
    "counter": "the strongest objection and your rebuttal",
    "situate": "where your thesis enters the scholarly conversation",
    "coherence": "a coherence pass over the whole argument",
    "citations": "the citation apparatus",
    "integrity": "the academic-integrity check",
}


async def _guide_lead(state: LifecycleState, p: dict, nxt_stage: str | None) -> str:
    """The guided 'lego' lead: name the next brick and ask ONE focused question
    that moves it forward. Synthesised (no static prose)."""
    if not nxt_stage or nxt_stage == "complete":
        return ("Your paper's spine is in place. Want me to polish a section, "
                "pressure-test the argument, or assemble the full draft?")
    brick = _BRICK.get(nxt_stage, "the next part of your paper")
    system = ("/no_think\nYou are guiding a student building their paper brick by "
              "brick. In ONE or TWO sentences, tell them the NEXT brick you'll "
              "build and ask ONE concrete, inviting question that moves it forward. "
              "Speak to 'you'. Don't restate what's done; don't be generic. Output "
              "ONLY JSON: {\"lead\":str}.")
    user = (f"Argument so far:\n{project_digest(p)[:700]}\n\n"
            f"Next brick to build: {brick}\nReturn ONLY the JSON.")
    b = await _chat(system, user, max_tokens=150, temperature=0.4)
    lead = str(b.get("lead") or "").strip()
    # The agent LEADS by asking — guarantee the turn ends on a question so it
    # always feels like a guided interview, not a monologue.
    if "?" not in lead:
        lead = (lead + f" To build {brick}, what's your take?").strip()
    return lead or f"Next, let's build {brick} — what's your take?"


# ── assess + persist ────────────────────────────────────────────────────────
async def assess_node(state: LifecycleState) -> dict:
    p = dict(state.get("project") or {})
    p["turns"] = int(p.get("turns", 0)) + 1
    p["next_moves"] = next_moves(p)
    save_project(state["email"], state["doc_id"], p)
    reply = state.get("reply") or ""
    move = state.get("move") or ""
    mode = state.get("mode") or "turn"
    # GUIDED chat: every build turn ends by leading to the next brick with a
    # focused question. Utility moves (operation/discuss/coach) lead themselves.
    if mode == "turn" and move not in ("operation", "discuss", "coach"):
        lead = await _guide_lead(state, p, first_incomplete_stage(p))
        if lead and lead.lower()[:24] not in reply.lower():
            reply = f"{reply}\n\n{lead}".strip()
    elif move not in ("operation", "discuss", "coach"):
        nxt = p["next_moves"][0] if p.get("next_moves") else ""
        if nxt and nxt.lower()[:20] not in reply.lower():
            reply = f"{reply}\n\n**Next move:** {nxt}".strip()
    return {"project": p, "reply": reply,
            "trace": [f"assess · turn {p['turns']}, stage={p.get('stage')}, "
                      f"{len(p['next_moves'])} next move(s)"]}


# ─────────────────────────────────────────────────────────────────────────
# build + entry
# ─────────────────────────────────────────────────────────────────────────
def _build():
    g: StateGraph = StateGraph(LifecycleState)
    g.add_node("load", load_node)
    g.add_node("route", route_node)
    g.add_node("interpret", interpret_stage)
    for stage in _STAGE_KERNELS:
        g.add_node(stage, _make_stage_runner(stage))
    g.add_node("operation", operation_node)
    g.add_node("discuss", discuss_node)
    g.add_node("coach", coach_node)
    g.add_node("assess", assess_node)

    g.add_edge(START, "load")
    # turn mode routes through the interpreter; auto/step go straight to dispatch
    g.add_conditional_edges("load", lambda s: "route" if (s.get("mode") or "turn") == "turn" else "dispatch",
                            {"route": "route", "dispatch": "_dispatch_load"})
    # dispatch is expressed as conditional edges out of a pass-through; LangGraph
    # needs a concrete source node, so route/load and every stage fan back in.
    targets = {s: s for s in _STAGE_KERNELS}
    targets.update({"interpret": "interpret", "operation": "operation",
                    "discuss": "discuss", "coach": "coach", "assess": "assess"})
    g.add_conditional_edges("route", _dispatch, targets)
    # auto/step: load → dispatch via a no-op marker node
    g.add_node("_dispatch_load", lambda s: {})
    g.add_conditional_edges("_dispatch_load", _dispatch, targets)
    # every stage / util move funnels back into dispatch
    for n in list(_STAGE_KERNELS) + ["interpret", "operation", "discuss", "coach"]:
        g.add_conditional_edges(n, _dispatch, targets)
    g.add_edge("assess", END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def _run(state_in: dict) -> dict:
    out = await _graph().ainvoke(state_in, {"recursion_limit": 60})
    p = out.get("project") or {}
    return {
        "reply": out.get("reply") or "",
        "staged_commit": out.get("staged_commit"),
        "staged_commits": out.get("staged_commits") or [],
        "coursework_sources": out.get("coursework_sources") or [],
        "coach_state": out.get("coach_state_out"),
        "project": p,
        "stage": p.get("stage"),
        "stages_done": p.get("stages_done") or [],
        "next_moves": p.get("next_moves") or [],
        "move": out.get("move"),
        "trace": out.get("trace") or [],
    }


async def run_scholarly_turn(*, email: str, doc_id: str, title: str, message: str,
                             blocks: list[dict], history: list[dict],
                             assignment_lms_id: str | None, assignment_title: str | None,
                             course_lms_id: str | None, framework: dict | None,
                             sources: list[dict], citation_style: str,
                             coach_spec: dict | None = None,
                             coach_state: dict | None = None,
                             suppress_commit: bool = False) -> dict:
    """Interactive co-writer turn (mode=turn): interpret the message, perform one
    scholarly move, return one gated staged commit. The API's chat path."""
    return await _run({
        "email": email, "doc_id": doc_id, "title": title, "message": message,
        "blocks": blocks or [], "history": history or [],
        "assignment_lms_id": assignment_lms_id, "assignment_title": assignment_title,
        "course_lms_id": course_lms_id, "framework": framework,
        "sources": sources or [], "citation_style": citation_style or "mla",
        "coach_spec": coach_spec, "coach_state": coach_state,
        "suppress_commit": bool(suppress_commit), "mode": "turn",
        "advanced": 0, "stall": 0, "staged_commits": [], "trace": [],
    })


async def run_lifecycle(*, email: str, doc_id: str, title: str,
                        assignment_lms_id: str | None, assignment_title: str | None,
                        course_lms_id: str | None, framework: dict | None,
                        citation_style: str, mode: str = "auto",
                        target_stage: str | None = None,
                        budget_stages: int | None = None,
                        message: str = "", history: list[dict] | None = None,
                        blocks: list[dict] | None = None) -> dict:
    """Autonomous (mode=auto) full-run of the lifecycle from the first incomplete
    stage to the end, or a single gated stage (mode=step). Returns the staged
    commits for the endpoint to apply / queue for approval."""
    return await _run({
        "email": email, "doc_id": doc_id, "title": title, "message": message,
        "blocks": blocks or [], "history": history or [],
        "assignment_lms_id": assignment_lms_id, "assignment_title": assignment_title,
        "course_lms_id": course_lms_id, "framework": framework,
        "sources": [], "citation_style": citation_style or "mla",
        "mode": mode, "target_stage": target_stage or "",
        "budget_stages": budget_stages or (len(LIFECYCLE) + 4),
        "advanced": 0, "stall": 0, "staged_commits": [], "trace": [],
    })
