"""Homework — agentic Word-document co-creation.

A student opens an assignment tile, then chats with the doc agent to
build a real document.  The agent pulls from the student's coursework
(assignment chunks + sibling materials linked by shared concepts) and
synthesises every sentence — nothing on the page is templated.

Pieces:
  • lifecycle_graph.py — the scholarly writing LIFECYCLE as a resumable
                      LangGraph state machine: interpret → thesis → argument →
                      evidence → structure → draft → counter → situate →
                      coherence → citations → integrity. Mode C — autonomous
                      full-run (mode=auto), gated stage-by-stage (mode=step), or
                      conversational co-writer (mode=turn, the /chat path).
  • stage_kernel.py — the reusable generate→evaluate(gate)→refine(budgeted
                      loop)→commit sub-graph every stage is built from.
  • project_model.py — the persisted argument model with merge-keyed
                      (idempotent) mutations + per-stage convergence criteria.
  • blocks.py       — block/op normalisation + coursework-source grouping.
  • writing_graph.py — standalone whole-paper map-reduce drafter (Travis's
                      design); the lifecycle's draft stage mirrors its
                      per-section loop but is driven by the argument model.
  • retrieval.py    — coursework grounding (assignment- or course-scoped).
  • docx_export.py  — structured blocks → a real .docx via python-docx.

The block model is deliberately small so the editor, the live preview,
and the .docx export all render from one source of truth:

    {"id": str, "type": "heading"|"paragraph", "level": 1..3, "text": str}
"""
