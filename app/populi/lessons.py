"""Populi Lessons ingestion — the course's real structure.

A Populi course is taught week by week through **Lessons**: each lesson page
carries the professor's own summary prose, the week's files, and external
LINKS to primary sources. The files-only sync missed the links and the
professor's voice entirely — both are core student material (Travis,
2026-07-11). This module crawls the lessons, stores the structure, and feeds
every piece of content into the SAME GridFS → embed_materials pipeline the
files use, so retrieval, key points, and concepts all see it with zero new
plumbing:

  (:LMSCourse)-[:HAS_LESSON]->(:LMSLesson {lms_id, title, position, summary})
  (:LMSCourse)-[:HAS_RESOURCE]->(:LMSResource ...)
      kind='Link'            — fetched target text (or raw PDF bytes) in GridFS
      kind='Lesson Summary'  — the professor's prose as text/plain in GridFS
      both carry lesson_id, so the course page can group by week.

Lesson pages are composed of ``.lesson-section`` blocks:
  -heading   the week title            -content  professor prose (in an IFRAME)
  -file      an attached file          -link     an external URL + label
Confirmed live on GME PAT I (offering 10735104), 2026-07-11.

Idempotent: lessons MERGE on lms_id; link/summary resources skip refetch when
they already carry mongo_id (summaries refetch when the prose hash changes).
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

MAX_LINK_BYTES = 8 * 1024 * 1024   # match material_extractor's cap
FETCH_TIMEOUT_MS = 25_000

LESSONS_INDEX_JS = r"""
() => {
  const out = []; const seen = {};
  document.querySelectorAll('a[href*="/lessons/"]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/\/lessons\/(\d+)\/show/);
    const t = (a.textContent || '').trim();
    if (m && t && !seen[m[1]]) { seen[m[1]] = 1; out.push({ id: m[1], title: t }); }
  });
  return out;
}
"""

LESSON_SECTIONS_JS = r"""
() => {
  const secs = [];
  document.querySelectorAll('.lesson-section').forEach(s => {
    const cls = (s.className || '').toString();
    if (cls.includes('lesson-section-link')) {
      const a = [...s.querySelectorAll('a[href]')].find(x => /^https?:/i.test(x.getAttribute('href') || ''));
      if (a) secs.push({ type: 'link', label: (a.textContent || '').trim(),
                         url: a.getAttribute('href') });
    } else if (cls.includes('lesson-section-file')) {
      const a = [...s.querySelectorAll('a[href*="/files/"]')].find(x => (x.textContent || '').trim());
      const m = a ? (a.getAttribute('href') || '').match(/\/files\/(\d+)/) : null;
      if (m) secs.push({ type: 'file', file_id: m[1] });
    } else if (cls.includes('lesson-section-content')) {
      const fr = s.querySelector('iframe');
      secs.push({ type: 'content', src: fr ? fr.getAttribute('src') : null,
                  text: fr ? '' : (s.innerText || '').trim() });
    } else if (cls.includes('lesson-section-heading')) {
      secs.push({ type: 'heading', text: (s.innerText || '').trim() });
    }
  });
  return secs;
}
"""


def _html_to_text(body: bytes) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    text = soup.get_text("\n")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


async def crawl_course_lessons(page, base: str, offering_id: str) -> list[dict]:
    """Walk the lessons index + each lesson page in the authenticated browser.
    Returns [{id, title, position, summary, links[], file_ids[]}]."""
    await page.goto(f"{base}/router/courseofferings/{offering_id}/lessons/index",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_selector('a[href*="/lessons/"]', timeout=10000)
    except Exception:
        return []
    lessons = await page.evaluate(LESSONS_INDEX_JS) or []
    out = []
    for pos, les in enumerate(lessons):
        lid = les["id"]
        try:
            await page.goto(f"{base}/router/courseofferings/{offering_id}/lessons/{lid}/show",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_selector(".lesson-section", timeout=10000)
            try:
                # the professor-prose iframe is injected AND navigated by JS —
                # it never carries a src attribute, so give it a beat to attach
                await page.wait_for_selector(".lesson-section-content iframe", timeout=6000)
                await page.wait_for_timeout(1200)
            except Exception:
                pass
            secs = await page.evaluate(LESSON_SECTIONS_JS) or []
        except Exception as e:
            logger.warning("[populi lessons] lesson %s failed: %s", lid, e)
            continue
        summary_parts, content_srcs, links, file_ids = [], [], [], []
        # content frames are only visible on page.frames (no src attribute)
        for fr in page.frames:
            u = fr.url or ""
            if f"/lessons/{lid}/" in u and u.rstrip("/").endswith("/content"):
                content_srcs.append(u)
        for sec in secs:
            if sec["type"] == "content":
                if sec.get("src"):
                    src = sec["src"]
                    src = src if src.startswith("http") else base + src
                    if src not in content_srcs:
                        content_srcs.append(src)
                elif sec.get("text"):
                    summary_parts.append(sec["text"])
            elif sec["type"] == "link" and sec.get("url"):
                links.append({"label": sec.get("label") or sec["url"], "url": sec["url"]})
            elif sec["type"] == "file" and sec.get("file_id"):
                file_ids.append(sec["file_id"])
        out.append({"id": lid, "title": les["title"], "position": pos,
                    "summary_inline": summary_parts, "content_srcs": content_srcs,
                    "links": links, "file_ids": file_ids})
    return out


async def persist_course_lessons(context, email: str, offering_id: str,
                                 base: str, lessons: list[dict]) -> dict:
    """Store lesson structure + fetch link targets + park the professor's
    prose — everything content-bearing lands in GridFS so embed_materials
    picks it up exactly like a file."""
    graph = get_student_graph(email)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    now = datetime.now(timezone.utc).isoformat()
    n_links = n_sums = 0
    for les in lessons or []:
        lid = les["id"]
        # assemble the professor's prose: inline text + iframe content pages
        # fetched through the authenticated session (reliable, no frame races)
        parts = list(les.get("summary_inline") or [])
        for src in les.get("content_srcs") or []:
            try:
                resp = await context.request.get(src, timeout=FETCH_TIMEOUT_MS)
                if resp.status == 200:
                    txt = _html_to_text(await resp.body())
                    if txt:
                        parts.append(txt)
            except Exception as e:
                logger.warning("[populi lessons] content fetch failed %s: %s", src, e)
        les["summary"] = "\n\n".join(parts).strip()
        graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
            MERGE (c)-[:HAS_LESSON]->(l:LMSLesson {lms_id: $lid})
            SET l.title = $title, l.position = $pos, l.summary = $summary,
                l.student_email = $email, l.url = $url, l.updated_at = $now
            """,
            {"email": email, "off": offering_id, "lid": lid, "title": les["title"],
             "pos": les["position"], "summary": les.get("summary") or "",
             "url": f"{base}/router/courseofferings/{offering_id}/lessons/{lid}/show",
             "now": now})
        # tag the week's files with their lesson (files themselves synced already)
        for fid in les.get("file_ids") or []:
            graph.query("MATCH (r:LMSResource {lms_id: $fid}) SET r.lesson_id = $lid",
                        {"fid": fid, "lid": lid})

        # ── the professor's prose → a text/plain resource ──
        summary = (les.get("summary") or "").strip()
        if len(summary) >= 80:
            rid = f"lesson-{lid}"
            digest = hashlib.sha256(summary.encode()).hexdigest()[:16]
            row = graph.query(
                "MATCH (r:LMSResource {lms_id: $rid}) RETURN r.summary_hash, r.mongo_id",
                {"rid": rid}).result_set
            if not (row and row[0][0] == digest and row[0][1]):
                grid_id = await bucket.upload_from_stream(
                    f"{les['title']} — professor's notes.txt", summary.encode(),
                    metadata={"student_email": email, "offering_id": offering_id,
                              "lesson_id": lid, "content_type": "text/plain",
                              "source": "populi-lesson"})
                graph.query(
                    """
                    MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
                    MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id: $rid})
                    SET r.name = $name, r.kind = 'Lesson Summary', r.lesson_id = $lid,
                        r.mongo_id = $mid, r.content_type = 'text/plain',
                        r.bytes = $b, r.summary_hash = $h, r.platform = 'populi',
                        r.embed_status = null, r.updated_at = $now
                    """,
                    {"email": email, "off": offering_id, "rid": rid, "lid": lid,
                     "name": f"{les['title']} — professor's notes",
                     "mid": str(grid_id), "b": len(summary.encode()),
                     "h": digest, "now": now})
                n_sums += 1

        # ── external links → fetch target, store readable content ──
        for link in les.get("links") or []:
            url = link["url"]
            rid = "link-" + hashlib.sha256(url.encode()).hexdigest()[:12]
            graph.query(
                """
                MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
                MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id: $rid})
                SET r.name = $name, r.kind = 'Link', r.url = $url,
                    r.lesson_id = $lid, r.platform = 'populi', r.updated_at = $now
                """,
                {"email": email, "off": offering_id, "rid": rid,
                 "name": link["label"], "url": url, "lid": lid, "now": now})
            row = graph.query("MATCH (r:LMSResource {lms_id: $rid}) RETURN r.mongo_id",
                              {"rid": rid}).result_set
            if row and row[0][0]:
                continue                                   # already fetched
            try:
                resp = await context.request.get(url, timeout=FETCH_TIMEOUT_MS)
                body = await resp.body()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                ok = resp.status == 200 and body and len(body) <= MAX_LINK_BYTES
            except Exception as e:
                logger.warning("[populi lessons] link fetch failed %s: %s", url, e)
                ok, body, ctype = False, b"", ""
            if not ok:
                graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                            "SET r.fetch_status = 'failed'", {"rid": rid})
                continue
            if "html" in ctype:
                body = _html_to_text(body).encode()
                ctype = "text/plain"
            grid_id = await bucket.upload_from_stream(
                f"{link['label']}.txt" if ctype == "text/plain" else link["label"], body,
                metadata={"student_email": email, "offering_id": offering_id,
                          "lesson_id": lid, "content_type": ctype, "url": url,
                          "source": "populi-link"})
            graph.query(
                "MATCH (r:LMSResource {lms_id: $rid}) "
                "SET r.mongo_id = $mid, r.content_type = $ct, r.bytes = $b, "
                "    r.fetch_status = 'ok', r.embed_status = null",
                {"rid": rid, "mid": str(grid_id), "ct": ctype, "b": len(body)})
            n_links += 1
            logger.info("[populi lessons] stored link %s (%d bytes)", link["label"], len(body))
    return {"lessons": len(lessons or []), "links_stored": n_links,
            "summaries_stored": n_sums}


_WEEK_RE = re.compile(r"week\s*(\d+)", re.I)


ASSIGNMENTS_INDEX_JS = r"""
() => {
  const out = []; const seen = {};
  document.querySelectorAll('a[href*="/assignments/"]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/\/assignments\/(\d+)\/show/);
    const t = (a.textContent || '').trim();
    if (m && t && !seen[m[1]]) { seen[m[1]] = 1; out.push({ id: m[1], title: t }); }
  });
  return out;
}
"""


async def crawl_course_assignments(page, base: str, offering_id: str) -> list[dict]:
    """The assignments index is the MASTER RECORD of what the essays are and
    their requirements (Travis, 2026-07-11). Walk it and capture each
    assignment's full prompt text from its show page."""
    await page.goto(f"{base}/router/courseofferings/{offering_id}/assignments/index",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_selector('a[href*="/assignments/"]', timeout=10000)
    except Exception:
        return []
    rows = await page.evaluate(ASSIGNMENTS_INDEX_JS) or []
    out = []
    for a in rows:
        aid = a["id"]
        try:
            await page.goto(f"{base}/router/courseofferings/{offering_id}/assignments/{aid}/show",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_selector(".course_offering_singlecol", timeout=10000)
            text = await page.evaluate(
                "() => (document.querySelector('.course_offering_singlecol')||{}).innerText || ''")
        except Exception as e:
            logger.warning("[populi assignments] %s failed: %s", aid, e)
            continue
        text = (text or "").strip()
        # the container leads with the assignment title — drop that line
        if text.startswith(a["title"]):
            text = text[len(a["title"]):].strip()
        out.append({"id": aid, "title": a["title"], "requirements": text})
    return out


def persist_course_assignments(email: str, offering_id: str, assignments: list[dict]) -> int:
    """Write the crawled requirements as the assignment's authoritative
    description. MERGE so an assignment the API sync hasn't seen yet still
    lands under the course."""
    graph = get_student_graph(email)
    now = datetime.now(timezone.utc).isoformat()
    n = 0
    for a in assignments or []:
        if not a.get("requirements"):
            continue
        graph.query(
            """
            MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
            MERGE (c)-[:HAS_ASSIGNMENT]->(x:LMSAssignment {lms_id:$aid})
            SET x.title = coalesce(x.title, $title), x.student_email = $email,
                x.description = $req, x.requirements_source = 'populi-assignments-index',
                x.updated_at = $now
            """,
            {"email": email, "off": offering_id, "aid": a["id"],
             "title": a["title"], "req": a["requirements"], "now": now})
        n += 1
    return n


_PAPERISH = re.compile(r"\b(essay|paper|report|research|thesis|exegesis)\b", re.I)
_DISCUSSish = re.compile(r"\bdiscussion\b", re.I)


def _kind_fallback(title: str, req: str) -> str:
    t = f"{title} {req[:400]}"
    if _PAPERISH.search(t):
        return "essay"
    if _DISCUSSish.search(t):
        return "discussion"
    return "other"


async def classify_assignments(email: str, offering_id: str) -> int:
    """Type each assignment (essay | discussion | other) so the UI only offers
    the Socratic paper builder where a paper is actually asked for (Travis,
    2026-07-11: Week 1 is discussion-only — no builder there). Qwen decides
    from the master-record requirements; keyword fallback if the model is
    away. Cached by requirements hash."""
    from app.qwen import QwenError, chat_json
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id, a.title, coalesce(a.description,''),
               a.deliverable_kind, a.kind_hash
        """, {"e": email, "off": offering_id}).result_set
    n = 0
    for aid, title, desc, kind, khash in rows:
        digest = hashlib.sha256(f"{title}|{desc}".encode()).hexdigest()[:16]
        if kind and khash == digest:
            continue
        decided = ""
        try:
            out = await chat_json(
                [{"role": "system", "content":
                    '/no_think Output ONLY {"kind":"essay|discussion|other"}. '
                    "Classify what this assignment asks the student to PRODUCE: "
                    "essay = a written paper/essay/report the student authors; "
                    "discussion = participation in a class discussion/forum; "
                    "other = anything else (exam, quiz, presentation, reading)."},
                 {"role": "user", "content": f"Title: {title}\nRequirements: {desc[:1200]}"}],
                max_tokens=24, temperature=0.0)
            v = str((out or {}).get("kind") or "").strip().lower()
            if v in ("essay", "discussion", "other"):
                decided = v
        except QwenError:
            pass
        if not decided:
            decided = _kind_fallback(title or "", desc or "")
        graph.query(
            "MATCH (a:LMSAssignment {lms_id:$aid}) "
            "SET a.deliverable_kind = $k, a.kind_hash = $h",
            {"aid": aid, "k": decided, "h": digest})
        n += 1
    return n


def build_course_weeks(email: str, offering_id: str) -> list[dict]:
    """The course as ONE week-first hierarchy (Travis, 2026-07-11: 100% of the
    material lives under its week — no separate files/assignments sections).
    Assignments attach to their week by the 'Week N' in their title; anything
    that can't be placed lands in a final 'Course-wide' group."""
    graph = get_student_graph(email)
    weeks = read_course_lessons(email, offering_id)
    for w in weeks:
        w["assignments"] = []
        m = _WEEK_RE.search(w.get("title") or "")
        w["_wk"] = int(m.group(1)) if m else None
    by_num = {w["_wk"]: w for w in weeks if w["_wk"] is not None}
    extra = {"id": "", "title": "Course-wide", "position": 10**6, "summary": "",
             "files": [], "links": [], "assignments": [], "_wk": None}

    rows = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id, a.title, a.due_date, coalesce(a.points,''),
               coalesce(a.deliverable_kind,''), coalesce(a.description,'')
        ORDER BY coalesce(a.due_date,'9999') ASC, a.title ASC
        """, {"email": email, "off": offering_id})
    for aid, title, due, points, kind, desc in rows.result_set:
        m = _WEEK_RE.search(title or "")
        target = by_num.get(int(m.group(1))) if m else None
        (target or extra)["assignments"].append(
            {"id": aid, "title": title or "Assignment", "due": due or "",
             "points": points or "",
             "kind": kind or _kind_fallback(title or "", desc or ""),
             "requirements": desc or ""})

    # files that never got a lesson tag still deserve a home
    placed = {f["id"] for w in weeks for f in w["files"]}
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.lesson_id IS NULL AND coalesce(r.kind,'') <> 'Lesson Summary'
        RETURN r.lms_id, r.name, r.kind, r.url, r.mongo_id
        """, {"off": offering_id})
    for rid, name, kind, url, mongo_id in res.result_set:
        if rid in placed:
            continue
        item = {"id": rid, "name": name or "", "kind": kind or "", "url": url or "",
                "ingested": bool(mongo_id), "fetch_status": ""}
        (extra["links"] if kind == "Link" else extra["files"]).append(item)

    if extra["assignments"] or extra["files"] or extra["links"]:
        weeks.append(extra)
    for w in weeks:
        w.pop("_wk", None)
    return weeks


async def lesson_key_points(email: str, offering_id: str, lesson_id: str) -> list[str]:
    """3-5 bullet key points of the professor's weekly summary — synthesised
    from THAT text only (no invention), cached on the lesson node keyed by the
    summary's hash so it regenerates only when the professor edits the week."""
    import json as _json
    graph = get_student_graph(email)
    row = graph.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse {lms_id:$off})
              -[:HAS_LESSON]->(l:LMSLesson {lms_id:$lid})
        RETURN l.summary, l.bullets_json, l.bullets_hash
        """, {"e": email, "off": offering_id, "lid": lesson_id}).result_set
    if not row or not (row[0][0] or "").strip():
        return []
    summary, cached, cached_hash = row[0]
    digest = hashlib.sha256(summary.encode()).hexdigest()[:16]
    if cached and cached_hash == digest:
        try:
            return _json.loads(cached)
        except Exception:
            pass
    from app.qwen import QwenError, chat_json
    sys_p = ('/no_think Output ONLY {"points":["..."]}. Distill the professor'
             "'s weekly summary into 3-5 crisp bullet points: what he wants the "
             "student to focus on, read, and take away this week. Use ONLY what "
             "the summary says — never invent readings, dates, or claims. Each "
             "point one sentence, concrete, in plain student-facing language.")
    try:
        out = await chat_json([{"role": "system", "content": sys_p},
                               {"role": "user", "content": f"WEEKLY SUMMARY:\n{summary[:5000]}"}],
                              max_tokens=500, temperature=0.2)
        points = [str(x).strip() for x in (out.get("points") or []) if str(x).strip()][:5]
    except QwenError as e:
        logger.warning("[lesson keypoints] model unavailable: %s", e)
        return []
    if points:
        graph.query(
            "MATCH (l:LMSLesson {lms_id:$lid}) "
            "SET l.bullets_json = $j, l.bullets_hash = $h",
            {"lid": lesson_id, "j": _json.dumps(points), "h": digest})
    return points


def read_week(email: str, offering_id: str, lesson_id: str) -> dict | None:
    """One week, complete: full professor summary, the week's assignments with
    live status (due, points, Socratic-paper progress), and its readings
    (files + links) with library availability."""
    graph = get_student_graph(email)
    weeks = build_course_weeks(email, offering_id)
    week = next((w for w in weeks if w.get("id") == lesson_id), None)
    if not week:
        return None
    # paper progress per assignment: the student's Socratic build state
    import json as _json
    for a in week.get("assignments") or []:
        a["progress"] = None
        row = graph.query(
            """
            MATCH (s:Student {email:$e})-[:HAS_PAPER]->(p:PaperDraft {assignment_lms_id:$aid})
            RETURN p.segments_json
            """, {"e": email, "aid": a["id"]}).result_set
        if row and row[0][0]:
            try:
                segs = _json.loads(row[0][0])
                done = sum(1 for x in segs if x.get("status") == "approved")
                started = sum(1 for x in segs if x.get("blocks") or x.get("status") != "pending")
                a["progress"] = {"total": len(segs), "approved": done,
                                 "started": bool(started)}
            except Exception:
                pass
    return week


def read_course_lessons(email: str, offering_id: str) -> list[dict]:
    """Weeks for the course page: each lesson with its files and links."""
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_LESSON]->(l:LMSLesson)
        RETURN l.lms_id, l.title, l.position, l.summary
        ORDER BY l.position
        """, {"email": email, "off": offering_id})
    lessons = [{"id": r[0], "title": r[1] or "", "position": r[2],
                "summary": r[3] or "", "files": [], "links": []}
               for r in rows.result_set]
    by_id = {l["id"]: l for l in lessons}
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.lesson_id IS NOT NULL
        RETURN r.lms_id, r.name, r.kind, r.url, r.lesson_id, r.mongo_id,
               coalesce(r.fetch_status,'')
        """, {"off": offering_id})
    for rid, name, kind, url, lid, mongo_id, fstat in res.result_set:
        l = by_id.get(lid)
        if not l:
            continue
        item = {"id": rid, "name": name or "", "kind": kind or "",
                "url": url or "", "ingested": bool(mongo_id),
                "fetch_status": fstat}
        if kind == "Link":
            l["links"].append(item)
        elif kind != "Lesson Summary":
            l["files"].append(item)
    return lessons
