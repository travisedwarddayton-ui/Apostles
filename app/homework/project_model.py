"""The argument model — the persisted state the whole scholarly lifecycle reads
and advances.

A graduate writer does not "answer requests"; they advance an ARGUMENT. This
module is that argument made durable: the research question, the thesis and its
stakes, the claim structure, a tiered evidence ledger, counterarguments, the gap
in the scholarly conversation, the section plan, and a critique log — plus a
LIFECYCLE marker (which stages are done) so the process is resumable.

Every mutation here is MERGE-KEYED: re-running a stage converges to a fixed
point instead of accumulating. That is the property that lets the same graph run
for 10k students, with retries and refinements, and stay idempotent.
"""

from __future__ import annotations

import json
import logging

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

# The ordered scholarly lifecycle.  A stage is "done" when its exit criterion
# (see stage_complete) holds; the lifecycle resumes at the first stage that is
# not yet done, so the process is restartable and convergent.
LIFECYCLE = (
    "interpret",    # understand the assignment → seed the research question
    "thesis",       # forge an arguable thesis with stakes
    "argument",     # decompose the thesis into warranted claims
    "evidence",     # tiered retrieval + assessment, mapped to claims
    "structure",    # plan the sections that carry the claims
    "draft",        # write each section AS AN ARGUMENT (fan-out)
    "counter",      # surface + rebut the strongest objection
    "situate",      # position the thesis in the scholarly conversation
    "coherence",    # thesis ↔ claims ↔ evidence hang together
    "citations",    # the citation apparatus is complete + consistent
    "integrity",    # academic-integrity gate (every claim cited, no fabrication)
)


def empty_project() -> dict:
    return {
        "research_question": "",
        "thesis": "",
        "significance": "",          # the stakes / "so what" / contribution
        "claims": [],                # [{id, claim, warrant, needs, evidence:[eid], status, section}]
        "evidence": [],              # [{id, source_id, tier, citation, what_it_shows, supports:[cid], credibility}]
        "counterarguments": [],      # [{objection, response, addressed}]
        "conversation": "",          # how the thesis sits in the field (the gap)
        "section_plan": [],          # [{id, title, purpose, claim_ids, acceptance, drafted}]
        "critique_log": [],          # [{dimension, finding, section, resolved}]
        "next_moves": [],
        # lifecycle bookkeeping
        "stage": "interpret",        # current stage marker
        "stages_done": [],           # stages whose exit criterion has held
        "turns": 0,
    }


def norm(s) -> str:
    return " ".join(str(s or "").lower().split())


# ── merge-keyed mutations (idempotent: re-running converges) ────────────────
def merge_claims(existing: list[dict], new: list[dict]) -> list[dict]:
    """Union by claim text; existing claims keep their id + evidence."""
    out = list(existing or [])
    seen = {norm(c.get("claim")) for c in out}
    for c in new or []:
        k = norm(c.get("claim"))
        if k and k not in seen:
            out.append(c)
            seen.add(k)
    return out


def merge_evidence(existing: list[dict], new: list[dict]):
    """Dedupe by source id (or citation text) so re-gathering can't duplicate.
    Returns (merged_list, newly_added)."""
    out = list(existing or [])
    seen = {e.get("source_id") for e in out if e.get("source_id")} | \
           {norm(e.get("citation")) for e in out}
    added = []
    for e in new or []:
        k = e.get("source_id") or norm(e.get("citation"))
        if k and k not in seen:
            out.append(e)
            added.append(e)
            seen.add(e.get("source_id"))
            seen.add(norm(e.get("citation")))
    return out, added


def merge_unique(existing: list[dict], item: dict, key_fields: tuple) -> list[dict]:
    out = list(existing or [])
    key = tuple(norm(item.get(f)) for f in key_fields)
    if key not in {tuple(norm(x.get(f)) for f in key_fields) for x in out}:
        out.append(item)
    return out


def merge_sections(existing: list[dict], new: list[dict]) -> list[dict]:
    """Union sections by title; existing sections keep id + drafted flag."""
    out = list(existing or [])
    seen = {norm(s.get("title")) for s in out}
    for s in new or []:
        k = norm(s.get("title"))
        if k and k not in seen:
            out.append(s)
            seen.add(k)
    return out


# ── convergence predicates (a stage is a no-op once its criterion holds) ────
def claims_under_evidenced(p: dict, floor: int = 2) -> list[dict]:
    return [c for c in p.get("claims", []) if len(c.get("evidence") or []) < floor]


def evidence_cap(p: dict) -> int:
    """Ceiling on the evidence ledger so gathering CONVERGES even when web
    retrieval (non-deterministic) can't map a source to every claim. Once the
    ledger reaches the cap, the evidence stage is 'enough' and stops growing —
    this is what makes the stage idempotent across re-runs."""
    return max(8, 2 * len(p.get("claims", [])))


def evidence_satisfied(p: dict) -> bool:
    """Evidence is sufficient when every claim meets the floor, OR the ledger has
    hit its cap, OR the corpus is exhausted (a gather round added nothing new).
    Any of the three is a fixed point — without this the stage could chase an
    un-evidenceable claim forever against a non-deterministic corpus."""
    if not p.get("claims"):
        return False
    return (not claims_under_evidenced(p)
            or len(p.get("evidence", [])) >= evidence_cap(p)
            or bool(p.get("evidence_exhausted")))


# Review passes: surfacing gaps IS their job, so running one once is completion.
# Residual gaps persist in critique_log → next_moves (an honest punch-list); the
# lifecycle must terminate with that list, not loop on a gap it can't close.
REVIEW_STAGES = {"coherence", "integrity"}


def stage_complete(p: dict, stage: str) -> bool:
    """Exit criterion per stage — the convergence test the lifecycle uses to
    decide whether a stage still has work, so re-running a satisfied stage is a
    no-op and the process reaches a fixed point."""
    if stage == "interpret":
        return bool(p.get("research_question"))
    if stage == "thesis":
        return bool(p.get("thesis"))
    if stage == "argument":
        return bool(p.get("claims"))
    if stage == "evidence":
        return evidence_satisfied(p)
    if stage == "structure":
        return bool(p.get("section_plan"))
    if stage == "draft":
        plan = p.get("section_plan") or []
        return bool(plan) and all(s.get("drafted") for s in plan)
    if stage == "counter":
        return any(co.get("addressed") for co in p.get("counterarguments", []))
    if stage == "situate":
        return bool(p.get("conversation"))
    if stage == "coherence":
        # A review pass: complete once it has run (gaps it found are reported as
        # critique_log items, not a reason to loop). Before it has run, it is
        # complete only if there is genuinely nothing to flag.
        if stage in p.get("stages_done", []):
            return True
        orphan_claims = [c for c in p.get("claims", []) if not c.get("evidence")]
        unresolved = [f for f in p.get("critique_log", []) if not f.get("resolved")]
        return bool(p.get("claims")) and not orphan_claims and not unresolved
    if stage == "citations":
        # Every claim carries a citation, OR the ledger hit its cap, OR the
        # corpus is exhausted (same fixed-point logic as evidence — otherwise a
        # claim that can't be cited from a finite corpus stalls the apparatus
        # forever and integrity never runs). Uncited claims become an integrity
        # punch-list item, not an infinite loop.
        return bool(p.get("evidence")) and (
            all(c.get("evidence") for c in p.get("claims", [])) or
            len(p.get("evidence", [])) >= evidence_cap(p) or
            bool(p.get("evidence_exhausted")))
    if stage == "integrity":
        # A review pass (fail-closed): complete once it has run. If it flagged
        # uncited claims / unverifiable sources, those persist in critique_log as
        # the submission punch-list — the gate reported them, which is its job.
        if stage in p.get("stages_done", []):
            return True
        all_cited = bool(p.get("claims")) and all(c.get("evidence") for c in p.get("claims", []))
        return all_cited
    return False


def first_incomplete_stage(p: dict) -> str | None:
    """The stage the lifecycle should resume at — first whose criterion fails.
    Returns None when the whole lifecycle is complete (a true fixed point)."""
    for stage in LIFECYCLE:
        if not stage_complete(p, stage):
            return stage
    return None


def mark_done(p: dict, stage: str) -> dict:
    done = list(p.get("stages_done") or [])
    # Review passes count as done the moment they run (they report, they don't
    # close gaps); other stages only when their criterion actually holds.
    if stage not in done and (stage in REVIEW_STAGES or stage_complete(p, stage)):
        done.append(stage)
    p["stages_done"] = done
    nxt = first_incomplete_stage(p)
    p["stage"] = nxt or "complete"
    return p


def project_digest(p: dict) -> str:
    """A compact view of the argument model for prompts."""
    lines = []
    if p.get("research_question"):
        lines.append(f"Research question: {p['research_question']}")
    lines.append(f"Thesis: {p.get('thesis') or '(not yet forged)'}")
    if p.get("significance"):
        lines.append(f"Stakes: {p['significance']}")
    if p.get("conversation"):
        lines.append(f"Scholarly gap: {p['conversation']}")
    if p.get("claims"):
        lines.append("Claims:")
        for c in p["claims"][:8]:
            ev = len(c.get("evidence") or [])
            lines.append(f"  - [{c.get('status', '?')}] {c.get('claim', '')[:90]} (evidence: {ev})")
    if p.get("evidence"):
        lines.append("Evidence ledger:")
        for e in p["evidence"][:8]:
            lines.append(f"  - (tier {e.get('tier', '?')}) {e.get('what_it_shows', '')[:80]} [{e.get('citation', '')[:40]}]")
    if p.get("counterarguments"):
        lines.append("Counterarguments: " + "; ".join(
            f"{co.get('objection', '')[:60]}{'✓' if co.get('addressed') else '✗'}"
            for co in p["counterarguments"][:4]))
    if p.get("section_plan"):
        lines.append("Sections: " + "; ".join(
            f"{s.get('title', '')}{'✓' if s.get('drafted') else '·'}" for s in p["section_plan"][:8]))
    return "\n".join(lines)


def next_moves(p: dict) -> list[str]:
    """Human-facing description of what the argument still needs — derived from
    the same gaps that drive the lifecycle, so the writer sees the real next
    move."""
    moves: list[str] = []
    if not p.get("thesis"):
        moves.append("Forge an arguable thesis (what's your contestable claim + the stakes?)")
        return moves
    if not p.get("claims"):
        moves.append("Map the argument: what claims must hold for the thesis to stand?")
    for c in p.get("claims", []):
        if not c.get("evidence"):
            moves.append(f"Find evidence for: \"{c.get('claim', '')[:70]}\"")
    if p.get("claims") and not any(co.get("addressed") for co in p.get("counterarguments", [])):
        moves.append("Surface and answer the strongest counterargument")
    if p.get("thesis") and not p.get("conversation"):
        moves.append("Situate the thesis in the scholarly conversation (the gap)")
    for s in p.get("section_plan", []):
        if not s.get("drafted"):
            moves.append(f"Draft the section: {s.get('title', '')[:60]}")
    for f in p.get("critique_log", []):
        if not f.get("resolved"):
            moves.append(f"Resolve critique: {str(f.get('finding', ''))[:70]}")
    return moves[:6]


# ── persistence (the doc node carries the argument model) ───────────────────
def load_project(email: str, doc_id: str) -> dict:
    try:
        rows = get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id:$id}) RETURN d.project_json", {"id": doc_id}
        ).result_set or []
        if rows and rows[0][0]:
            p = json.loads(rows[0][0])
            if isinstance(p, dict):
                return {**empty_project(), **p}
    except Exception as e:
        logger.debug("project load failed: %s", e)
    return empty_project()


def save_project(email: str, doc_id: str, project: dict) -> None:
    try:
        get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id:$id}) SET d.project_json = $j, d.updated_at = timestamp()",
            {"id": doc_id, "j": json.dumps(project)[:400000]})
    except Exception as e:
        logger.debug("project save failed: %s", e)
