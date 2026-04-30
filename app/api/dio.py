"""Dio overview — the landing tab that answers "what should I be doing?"

One endpoint, one round-trip: time-bucketed work + analytics + positive
streaks all at once so the dashboard can render in a single paint.
"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_neo4j

router = APIRouter()


def _student_email(request: Request) -> str:
    return (
        request.headers.get("X-Student-Email")
        or get_session_email(request)
    )


@router.get("/dio/overview")
async def dio_overview(request: Request):
    """One-shot landing-tab payload.

    Buckets:
      - today        : items due today + study blocks scheduled today
      - this_week    : items due in the next 7 days (excluding today)
      - this_month   : items due in the next 30 days (excluding today + this_week)
      - completed_recent : the last 5 marked-complete assignments

    Analytics (all graph-derived, no extra LLM calls):
      - completion_rate_30d  : % of graded assignments at >= 80% in last 30 days
      - hours_studied_week   : sum of StudyBlock durations this week
      - hours_by_course_week : per-course breakdown for stacked-bar viz
      - weak_spots           : count of concepts < 75% (filtered: past-due, >=5pts, >=2 asg)
      - cross_course_threads : count of concepts in 2+ courses
      - at_risk_courses      : courses with avg grade < 70%
      - streak_days          : consecutive days with at least one StudyBlock OR completion
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    today = datetime.now(timezone.utc).date()
    today_iso = today.isoformat()
    week_end = (today + timedelta(days=7)).isoformat()
    month_end = (today + timedelta(days=30)).isoformat()

    driver = get_neo4j()
    with driver.session() as s:
        # ---- Time-bucketed assignments ----
        bucket_rows = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.due_date IS NOT NULL AND a.due_date <> ''
              AND a.due_date >= $today AND a.due_date < $month_end
              AND a.completed_at IS NULL
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            WITH a, c, substring(a.due_date, 0, 10) AS due_day
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.due_date AS due_date,
                   a.points AS points,
                   coalesce(a.material_kind, 'assignment') AS kind,
                   coalesce(a.synthesized, false) AS synthesized,
                   c.title AS course_title,
                   c.color AS course_color,
                   c.lms_id AS course_lms_id,
                   due_day
            ORDER BY a.due_date ASC
            LIMIT 60
            """,
            email=email, today=today_iso, month_end=month_end,
        ))

        # ---- Today's study blocks + week's blocks (for hours_studied) ----
        sb_rows = list(s.run(
            """
            MATCH (b:StudyBlock {student_email: $email})
            WHERE b.block_date >= $today AND b.block_date < $month_end
            RETURN b.id AS id, b.title AS title, b.block_date AS block_date,
                   b.start AS start, b.end AS end, b.duration_min AS duration_min,
                   b.course_title AS course_title, b.color AS color,
                   b.theme AS theme, b.importance AS importance,
                   b.assignment_lms_ids AS assignment_lms_ids
            ORDER BY b.block_date, b.start
            """,
            email=email, today=today_iso, month_end=month_end,
        ))

        # ---- Recent completions (positive signal) ----
        completed = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.completed_at IS NOT NULL
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.completed_at AS completed_at,
                   c.title AS course_title, c.color AS course_color
            ORDER BY a.completed_at DESC
            LIMIT 6
            """,
            email=email,
        ))

        # ---- Completion rate: graded in last 30 days at >= 80% ----
        comp_rate = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.submission_score IS NOT NULL
              AND coalesce(a.points_possible, a.points, 0) > 0
              AND a.due_date IS NOT NULL
              AND a.due_date >= $back_30
              AND a.due_date <= $today_iso
            WITH (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
            RETURN count(*) AS total,
                   sum(CASE WHEN pct >= 80 THEN 1 ELSE 0 END) AS strong
            """,
            email=email,
            back_30=(today - timedelta(days=30)).isoformat(),
            today_iso=today_iso,
        ).single()

        # ---- Weak spots count (uses same filter as /coach/weaknesses) ----
        weak_count = s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
                  (lc:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
            WHERE a.submission_score IS NOT NULL
              AND coalesce(a.points_possible, a.points, 0) >= 5
              AND (a.due_date IS NULL OR a.due_date <= $today_iso)
            WITH g, a,
                 (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
            WITH g, count(DISTINCT a) AS n, avg(pct) AS avg_pct
            WHERE n >= 2 AND avg_pct < 75.0
            RETURN count(g) AS weak_count
            """,
            email=email, today_iso=today_iso,
        ).single()

        # ---- Cross-course concept threads ----
        cross = s.run(
            """
            MATCH (g:Concept {student_email: $email})
            WHERE g.course_count >= 2
            RETURN count(g) AS n
            """,
            email=email,
        ).single()

        # ---- Per-course average grade (last 60 days) → at-risk count ----
        course_grades = list(s.run(
            """
            MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a:LMSAssignment)
            WHERE a.submission_score IS NOT NULL
              AND coalesce(a.points_possible, a.points, 0) > 0
              AND a.due_date IS NOT NULL AND a.due_date >= $back_60
            WITH c, (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
            WITH c, avg(pct) AS avg_pct, count(*) AS n
            WHERE n >= 1
            RETURN c.lms_id AS lms_id, c.title AS title, c.color AS color,
                   round(avg_pct * 10) / 10.0 AS avg_pct, n
            ORDER BY avg_pct ASC
            """,
            email=email,
            back_60=(today - timedelta(days=60)).isoformat(),
        ))

        # ---- Streak: consecutive days with a StudyBlock OR completion (back from today) ----
        active_days_rows = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.completed_at IS NOT NULL
            RETURN DISTINCT substring(a.completed_at, 0, 10) AS day
            UNION
            MATCH (b:StudyBlock {student_email: $email})
            WHERE b.block_date IS NOT NULL
            RETURN DISTINCT substring(b.block_date, 0, 10) AS day
            """,
            email=email,
        ))

    # ---- Bucket the assignments in Python ----
    bucket = {"today": [], "this_week": [], "this_month": []}
    for r in bucket_rows:
        d = r["due_day"]
        item = {
            "lms_id": r["lms_id"],
            "title": r["title"],
            "due_date": r["due_date"],
            "points": r["points"],
            "kind": r["kind"],
            "synthesized": r["synthesized"],
            "course_title": r["course_title"],
            "course_color": r["course_color"] or "#4A90D9",
            "course_lms_id": r["course_lms_id"],
        }
        if d == today_iso:
            bucket["today"].append(item)
        elif d < week_end:
            bucket["this_week"].append(item)
        else:
            bucket["this_month"].append(item)

    # ---- Bucket study blocks ----
    sb_today = []
    sb_week  = []   # study blocks in (+1 .. +7 days)
    sb_month = []   # study blocks in (+7 .. +30 days)
    sb_week_total = 0
    sb_by_course: dict[str, dict] = {}
    for b in sb_rows:
        d = b["block_date"][:10] if b["block_date"] else ""
        item = {
            "id": b["id"], "title": b["title"], "block_date": b["block_date"],
            "start": b["start"], "end": b["end"],
            "duration_min": b["duration_min"], "course_title": b["course_title"],
            "color": b["color"] or "#4A90D9",
            "theme": b["theme"], "importance": b["importance"],
            "kind": b.get("kind") or "prep",
            "assignment_lms_ids": b["assignment_lms_ids"] or [],
        }
        if d == today_iso:
            sb_today.append(item)
        elif d and d < week_end:
            sb_week.append(item)
        elif d:
            sb_month.append(item)
        # Week aggregate (today + next 7) for the analytics tile.
        if d and d < week_end:
            mins = b["duration_min"] or 0
            sb_week_total += mins
            ck = b["course_title"] or "Other"
            sb_by_course.setdefault(ck, {"course": ck, "color": item["color"], "minutes": 0})
            sb_by_course[ck]["minutes"] += mins

    # ---- Streak calc ----
    active_days = sorted({r["day"] for r in active_days_rows if r["day"]}, reverse=True)
    streak = 0
    cursor = today
    for day in active_days:
        if day == cursor.isoformat():
            streak += 1
            cursor -= timedelta(days=1)
        elif day > cursor.isoformat():
            continue
        else:
            break

    total_graded = (comp_rate["total"] or 0) if comp_rate else 0
    strong_graded = (comp_rate["strong"] or 0) if comp_rate else 0
    completion_rate = round((strong_graded / total_graded) * 100) if total_graded else None

    at_risk = [c for c in course_grades if c["avg_pct"] is not None and c["avg_pct"] < 70]

    return {
        "ok": True,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "buckets": {
            "today": {
                "due": bucket["today"],
                "study_blocks": sb_today,
            },
            "this_week": {
                "due": bucket["this_week"],
                "study_blocks": sb_week,
            },
            "this_month": {
                "due": bucket["this_month"],
                "study_blocks": sb_month,
            },
        },
        "completed_recent": [
            {
                "lms_id": r["lms_id"], "title": r["title"],
                "completed_at": r["completed_at"],
                "course_title": r["course_title"],
                "course_color": r["course_color"] or "#4A90D9",
            }
            for r in completed
        ],
        "analytics": {
            "completion_rate_30d": completion_rate,
            "graded_30d": total_graded,
            "hours_studied_week_min": sb_week_total,
            "hours_by_course_week": sorted(sb_by_course.values(),
                                           key=lambda x: x["minutes"], reverse=True),
            "weak_spots": (weak_count["weak_count"] if weak_count else 0) or 0,
            "cross_course_threads": (cross["n"] if cross else 0) or 0,
            "course_grades": [
                {
                    "lms_id": c["lms_id"], "title": c["title"],
                    "color": c["color"] or "#4A90D9",
                    "avg_pct": c["avg_pct"], "n": c["n"],
                }
                for c in course_grades
            ],
            "at_risk_courses": [
                {"lms_id": c["lms_id"], "title": c["title"], "avg_pct": c["avg_pct"]}
                for c in at_risk
            ],
            "streak_days": streak,
        },
    }
