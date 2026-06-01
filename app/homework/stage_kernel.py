"""The deliberation kernel — one reusable LangGraph sub-graph that turns a
single scholarly stage into a real reasoning loop instead of a single LLM call.

Every stage of the lifecycle (thesis, argument, evidence, structure, counter,
situate, coherence …) is an instance of THIS topology:

    START → generate → evaluate ─┬─ strong ───────────────▶ commit → END
                                 ├─ weak & budget left ──▶ refine → evaluate   (loop)
                                 └─ weak & budget spent ─▶ commit → END

  · generate — propose the stage's artifact (a thesis, a claim set, an evidence
               assessment, a draft …).
  · evaluate — a GATE: judge the proposal against the stage's acceptance bar and
               return verdict ∈ {strong, weak} + concrete findings.
  · refine   — repair the proposal using the findings; bounded by a budget so a
               reflective loop on a single-threaded LLM can't run forever.
  · commit   — apply the (merge-keyed, idempotent) mutation to the argument
               model and produce the reply / staged commit.

A stage supplies four async callables `(generate, evaluate, refine, commit)` and
a refine budget; the kernel wires the loop, the gate, and the budget. This is
the decomposition the whole lifecycle is built on — not a thin router over
single calls.
"""

from __future__ import annotations

import logging
import operator
from typing import Annotated, Awaitable, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

logger = logging.getLogger(__name__)


class KernelState(TypedDict, total=False):
    # context handed in by the lifecycle node (read-only to the kernel)
    ctx: dict
    project: dict
    # deliberation scratch
    proposal: dict
    verdict: str            # "strong" | "weak"
    findings: list
    round: int
    max_rounds: int
    # outputs the lifecycle node reads back
    reply: str
    staged_commit: dict | None
    coursework_sources: list
    committed: bool
    converged: bool         # the stage was already satisfied — generate was a no-op
    trace: Annotated[list, operator.add]


StageFn = Callable[[KernelState], Awaitable[dict]]


def build_stage_kernel(
    name: str,
    *,
    generate: StageFn,
    evaluate: StageFn,
    refine: StageFn,
    commit: StageFn,
    max_rounds: int = 2,
):
    """Compile the generate→evaluate→refine→commit sub-graph for one stage."""

    async def generate_node(state: KernelState) -> dict:
        out = await generate(state)
        out.setdefault("round", 0)
        out.setdefault("max_rounds", max_rounds)
        out["trace"] = [f"[{name}] generate"] + (out.get("trace") or [])
        return out

    async def evaluate_node(state: KernelState) -> dict:
        # A converged (no-op) generate short-circuits the gate: nothing to judge.
        if state.get("converged"):
            return {"verdict": "strong", "findings": [], "trace": [f"[{name}] evaluate · converged"]}
        out = await evaluate(state)
        verdict = str(out.get("verdict") or "strong").lower()
        if verdict not in ("strong", "weak"):
            verdict = "strong"
        findings = [f for f in (out.get("findings") or []) if f]
        return {"verdict": verdict, "findings": findings,
                "trace": [f"[{name}] evaluate · {verdict} ({len(findings)} findings)"]}

    async def refine_node(state: KernelState) -> dict:
        out = await refine(state)
        out["round"] = int(state.get("round", 0)) + 1
        out["trace"] = [f"[{name}] refine · round {out['round']}"] + (out.get("trace") or [])
        return out

    async def commit_node(state: KernelState) -> dict:
        out = await commit(state)
        out.setdefault("committed", True)
        unresolved = state.get("verdict") == "weak"
        out["trace"] = [f"[{name}] commit" + (" (budget spent, best-effort)" if unresolved else "")] \
            + (out.get("trace") or [])
        return out

    def gate(state: KernelState) -> str:
        """The acceptance gate + refine budget."""
        if state.get("verdict") == "weak" and int(state.get("round", 0)) < int(state.get("max_rounds", max_rounds)):
            return "refine"
        return "commit"

    g: StateGraph = StateGraph(KernelState)
    g.add_node("generate", generate_node)
    g.add_node("evaluate", evaluate_node)
    g.add_node("refine", refine_node)
    g.add_node("commit", commit_node)

    g.add_edge(START, "generate")
    g.add_edge("generate", "evaluate")
    g.add_conditional_edges("evaluate", gate, {"refine": "refine", "commit": "commit"})
    g.add_edge("refine", "evaluate")     # the reflection loop
    g.add_edge("commit", END)
    return g.compile()
