"""Back-fill (:LMSModule)-[:HAS_ITEM]->(:LMSAssignment) edges using
Canvas's module_items API.

The original Brightspace crawler stored modules and assignments but did
not call /api/v1/courses/{cid}/modules/{mid}/items, so every assignment
ended up "standalone" in the dashboard tree.  This script:

  1. Lists every (course, module) for the student.
  2. For each module, GETs ?per_page=100 worth of items via Canvas API
     using the student's cookies (PortalSession).
  3. For each item with content_type='Assignment' or 'Quiz' or
     'Discussion', MERGEs HAS_ITEM from module to LMSAssignment whose
     lms_id matches content_id.

Idempotent.  Stamps a.module_lms_id on each linked assignment so future
runs of the crawler don't have to re-do this.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone

import httpx

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j

EMAIL = "joel.bertram@spartans.ut.edu"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Dio/module-linker"


def _course_host(course_lms_id: str) -> str:
    """All UT courses live on utampa.instructure.com.  We could read this
    from the course node but hard-coding the canvas host is fine here."""
    return "utampa.instructure.com"


def _cookies_for(email: str, host: str) -> dict[str, str]:
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (ps:PortalSession {student_email: $email})
            WHERE ps.status = 'active'
              AND (ps.university_domain = $host OR $host ENDS WITH ps.university_domain)
            RETURN ps.cookies_json AS cookies LIMIT 1
            """,
            email=email, host=host,
        ).single()
        if not r:
            r = s.run(
                "MATCH (ps:PortalSession {student_email: $email}) "
                "WHERE ps.status = 'active' RETURN ps.cookies_json AS cookies LIMIT 1",
                email=email,
            ).single()
    if not r:
        return {}
    raw = json.loads(r["cookies"])
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for c in raw:
            n, v = c.get("name"), c.get("value")
            if n and v:
                out[n] = v
    elif isinstance(raw, dict):
        out = {k: v for k, v in raw.items() if isinstance(v, str)}
    return out


def _list_modules() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (c:LMSCourse {student_email: $e})-[:HAS_MODULE]->(m:LMSModule)
            RETURN c.lms_id AS course_lms_id, c.title AS course_title,
                   m.lms_id AS module_lms_id, m.title AS module_title
            ORDER BY c.title, m.position
            """,
            e=EMAIL,
        ).data()
    return rows


def _fetch_module_items(host: str, course_id: str, module_id: str,
                       cookies: dict[str, str]) -> list[dict]:
    url = f"https://{host}/api/v1/courses/{course_id}/modules/{module_id}/items?per_page=100"
    with httpx.Client(cookies=cookies, follow_redirects=True, timeout=30,
                      headers={"User-Agent": USER_AGENT, "Accept": "application/json"}) as c:
        r = c.get(url)
        r.raise_for_status()
    try:
        return r.json()
    except (ValueError, json.JSONDecodeError):
        return []


def _link(module_lms_id: str, content_id: str,
          item_title: str | None = None,
          course_lms_id: str | None = None) -> bool:
    """MERGE (m)-[:HAS_ITEM]->(a).

    Tries by lms_id first.  If no match — common for Canvas Quiz items
    where module_items.content_id is the quiz_id but the assignment node
    keys on assignment_id — falls back to a case-insensitive title match
    scoped to the course.
    """
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (m:LMSModule {student_email: $e, lms_id: $mid})
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $aid})
            MERGE (m)-[:HAS_ITEM]->(a)
            SET a.module_lms_id = $mid
            RETURN m, a
            """,
            e=EMAIL, mid=module_lms_id, aid=str(content_id),
        ).single()
        if r:
            return True
        if not item_title or not course_lms_id:
            return False
        # Title fallback — pick the closest match within the course
        # whose lowercased title equals the item's lowercased title.
        r2 = s.run(
            """
            MATCH (c:LMSCourse {student_email: $e, lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE toLower(a.title) = toLower($title)
            WITH a LIMIT 1
            MATCH (m:LMSModule {student_email: $e, lms_id: $mid})
            MERGE (m)-[:HAS_ITEM]->(a)
            SET a.module_lms_id = $mid
            RETURN a
            """,
            e=EMAIL, mid=module_lms_id, cid=course_lms_id, title=item_title,
        ).single()
    return r2 is not None


def main() -> None:
    modules = _list_modules()
    print(f"[modules] {len(modules)} modules to inspect")

    by_host: dict[str, dict[str, str]] = {}  # host -> cookies
    linked = skipped = no_node = 0

    for m in modules:
        host = _course_host(m["course_lms_id"])
        if host not in by_host:
            by_host[host] = _cookies_for(EMAIL, host)
        cookies = by_host[host]

        try:
            items = _fetch_module_items(
                host, m["course_lms_id"], m["module_lms_id"], cookies,
            )
        except httpx.HTTPError as e:
            print(f"  [http-fail] {m['course_title']}/{m['module_title']}: {e}")
            continue

        asg_items = [
            it for it in items
            if it.get("type") in ("Assignment", "Quiz", "Discussion")
            and it.get("content_id")
        ]
        if not asg_items:
            print(f"  [empty] {m['course_title'][:30]:30s} / {m['module_title'][:35]:35s} (0 items)")
            continue

        for it in asg_items:
            ok = _link(
                m["module_lms_id"], str(it["content_id"]),
                item_title=it.get("title"),
                course_lms_id=m["course_lms_id"],
            )
            if ok:
                linked += 1
            else:
                no_node += 1

        titles = ", ".join(it.get("title", "?")[:25] for it in asg_items[:3])
        more = f" +{len(asg_items) - 3} more" if len(asg_items) > 3 else ""
        print(f"  [ok]   {m['course_title'][:30]:30s} / {m['module_title'][:35]:35s} → {len(asg_items)} items: {titles}{more}")

    print()
    print(f"[done] linked={linked}  no_matching_assignment_node={no_node}")


if __name__ == "__main__":
    main()
