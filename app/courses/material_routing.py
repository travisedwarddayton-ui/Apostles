"""Single source of truth for where a material tile routes in the SPA.

The `/study` SPA router (`dashboard.html: select()`) dispatches by `thread_id`
prefix. A material that is linked to a gradable assignment (via
`(:LMSAssignment)-[:HAS_RESOURCE]->(:LMSResource)`, populated by
`app/sync/assignment_resource_linker.py`) should open the homework writing
workspace; everything else opens the material viewer ('syllabus' view).

Keeping this in one function prevents the three tile-producing queries
(course intelligence + the two concept-enrichment helpers) from drifting —
which is exactly how the original assignment->syllabus bug arose.
"""

from __future__ import annotations


def material_thread_id(resource_id: str, assignment_lms_id: str | None) -> str:
    """thread_id for a material tile.

    linked-to-a-gradable-assignment -> the homework workspace
    (`assignment-<lms_id>`); otherwise the material viewer
    (`syllabus-<resource_id>`, the historical default).
    """
    if assignment_lms_id:
        return f"assignment-{assignment_lms_id}"
    return f"syllabus-{resource_id}"
