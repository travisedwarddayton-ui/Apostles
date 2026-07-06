# ADR: Link assignment instruction-PDFs to gradable assignments

Status: accepted (2026-06-30)

## Problem (the reported bug)

In the `/study` SPA, opening a course → clicking an **Assignment** material tile
navigates to the **Syllabus** view instead of anything assignment-specific.

Root cause (verified in code):

- Every material tile is given a `thread_id` hardcoded as `f"syllabus-{rid}"`
  regardless of the material's `kind`
  (`app/courses/course_intelligence_graph.py`, and the same pattern in
  `app/concepts/enrichment.py` ×2).
- The SPA router `select()` (`app/templates/dashboard.html`) dispatches **purely
  by `thread_id` prefix**: any `syllabus-*` id → the syllabus view. There is no
  assignment branch.

So an assignment-kind material renders an "assignment" tile but carries a
`syllabus-<id>` id → it lands on Syllabus.

## The deeper blocker (verified against the live FalkorDB)

The thing a student clicks and the thing that can be *written with dio* are two
different nodes:

- **Tile** = `LMSResource` — the assignment's **instructions PDF** in the
  course-content area. Keyed by `resource_id` (e.g. `d2l:472324:topic:12238966`).
- **Homework workspace** = driven by `LMSAssignment` — the **gradable item**
  (numeric `lms_id` e.g. `1066042`). `openHomeworkDoc()` / `run_mold()` strictly
  require `LMSAssignment.lms_id`.

On the real student graph these are **not linked**: 0 `HAS_RESOURCE` edges exist,
ids and URLs are in different namespaces, and `LMSAssignment.course_lms_id` is
null (course association is only via the `(:LMSCourse)-[:HAS_ASSIGNMENT]->`
edge). The `(:LMSAssignment)-[:HAS_RESOURCE]->(:LMSResource)` relationship type
is already *queried* (`app/api/lms.py`, `app/api/brightspace.py`) but never
written by the canonical persister.

## Decision

Populate the missing link in the **sync pipeline**, then route linked tiles to
the homework workspace; unlinked tiles fall back to the (existing) material
viewer.

1. **Data layer** — new idempotent, additive sweep
   `app/sync/assignment_resource_linker.py`, wired as a node in
   `course_sync_graph` after `content_extractor` (so `material_kind` is set) and
   after assignments exist. It MERGEs `(:LMSAssignment)-[:HAS_RESOURCE]->(:LMSResource)`
   only for **confident** matches.

2. **Matching** (general; no hardcoded titles) — per course, token-overlap of
   normalized titles (reusing `cite_resolver._title_tokens`), dropping generic
   noise words. A link is committed only when the best candidate clears
   `THRESH=0.6` **and** the top cluster (candidates within `MARGIN=0.15` of best)
   collapses to a **single distinct assignment title** — i.e. the only
   ambiguity is duplicate gradebook rows of the *same* assignment, which we
   tie-break deterministically (lowest `lms_id`). When the top cluster contains
   two *different* assignment titles, it is genuinely ambiguous → **skip**
   (leave unlinked, fall back to viewer). Never deletes; safe to re-run.

   Dry-run validation on a real graph (`ksm6079@nyu.edu`, 15 assignment-kind
   resources, 194 assignments): the "ambiguity" was overwhelmingly *duplicate
   assignment titles*, not wrong matches — confirming the dedup tie-break is the
   correct gate. True cross-title ambiguity (e.g. two different Hip-Hop
   assignments) correctly falls back.

3. **Routing** — single source of truth `app/courses/material_routing.py:
   material_thread_id(resource_id, assignment_lms_id)`:
   - linked → `f"assignment-{assignment_lms_id}"`
   - else  → `f"syllabus-{resource_id}"` (unchanged behavior)
   Applied at all three tile-producing queries; each query adds an
   `OPTIONAL MATCH (a:LMSAssignment)-[:HAS_RESOURCE]->(r)` and passes
   `a.lms_id` through.

4. **SPA** — `select()` gains an `assignment-` branch that calls
   `window.dio.openHomeworkDoc({assignment_lms_id})` and returns early (the
   homework opener drives its own view switch). The tile CTA reads "write with
   dio →" for linked assignment tiles.

## Consequences

- The link is populated on the next per-course sync (idempotent), and can be
  back-filled by running the sweep directly.
- Unlinked assignment instruction-PDFs (genuinely ambiguous or no gradebook
  counterpart) still open in the material viewer — the agreed fallback.
- `app/api/lms.py` / `app/api/brightspace.py` `HAS_RESOURCE` queries start
  returning rows for the first time.
