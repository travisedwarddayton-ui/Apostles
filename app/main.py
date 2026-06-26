from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.auth.router import router as auth_router
from app.sync.router import router as sync_router
from app.graph.router import router as graph_router
from app.nudges.router import router as nudges_router
from app.api.chat import router as chat_router
from app.api.emails import router as emails_router
from app.api.portal import router as portal_router
from app.api.charts import router as charts_router
from app.api.alerts import router as alerts_router
from app.api.calendar import router as calendar_api_router
from app.api.gmail_actions import router as gmail_actions_router
from app.api.profile import router as profile_router
from app.api.brightspace import router as brightspace_router
from app.api.lms import router as lms_router
from app.api.coach import router as coach_router
from app.api.dio import router as dio_router
from app.api.skills import router as skills_router
from app.api.agency import router as agency_router
from app.api.portfolio import router as portfolio_router
from app.api.anthropic_shim import router as anthropic_shim_router
from app.api.syllabus import router as syllabus_router
# v5 semantic-layer surfaces — first-class concepts, today brief, thread dock
from app.api.concepts import router as concepts_router
from app.api.today import router as today_router
from app.api.threads import router as threads_router
from app.api.homework import router as homework_router
from app.api.sync import router as sync_api_router
from app.api.initiative import router as initiative_router
from app.neo4j_driver import get_student_graph
from app.config import settings
from app.store import get_student_by_email
from app.graph.queries import get_courses, get_upcoming_deadlines, get_calendar_events, get_calendar_week_items
from app.nudges.engine import generate_nudges


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio, logging, os
    log = logging.getLogger(__name__)
    try:
        from app.schema.migrate import run_migrations
        await run_migrations()
    except Exception as e:
        log.warning(f"Migration warning: {e}")

    try:
        from app.mongo_driver import ensure_mongo_indexes
        await ensure_mongo_indexes()
    except Exception as e:
        log.warning(f"Mongo index ensure warning: {e}")

    # Pre-warm the embedder + reranker so the first user chat doesn't
    # eat the 10-30 s model-load tax. Both are sentence-transformers /
    # transformers models that lazy-load via @lru_cache on first call —
    # we just trigger that call here. Run off the event loop so a slow
    # GPU init doesn't block startup probes.
    async def _warm_models():
        import asyncio
        def _do():
            try:
                from app.graph.embedder import get_model
                get_model()
                log.info("embedder warmed")
            except Exception as e:
                log.warning(f"embedder warmup failed: {e}")
            try:
                from app.graph import reranker
                reranker.warmup()
                log.info("reranker warmed")
            except Exception as e:
                log.warning(f"reranker warmup failed: {e}")
        await asyncio.to_thread(_do)
    asyncio.create_task(_warm_models())

    # Material-extractor daemon — keeps sweeping LMS resources/assignments
    # Retired: material_extractor.run_daemon (was crash-looping). Replaced
    # by ContentExtractor LangGraph, triggered on-demand via
    # POST /api/sync/extract-content. Set MATERIAL_DAEMON=1 to re-enable
    # the old daemon for debugging.
    extractor_task = None
    if os.environ.get("MATERIAL_DAEMON") == "1":
        from app.sync.material_extractor import run_daemon
        extractor_task = asyncio.create_task(
            run_daemon(fastapi_url="http://localhost:8000")
        )
        log.info("material_extractor daemon started (legacy mode)")
    else:
        log.info("material_extractor daemon disabled — use POST /api/sync/extract-content")

    # Grade-sync daemon — pulls Canvas submission scores hourly so the
    # Coach's weakness signals stay current.
    async def _grade_loop():
        from app.sync.grade_sync import sync_all_students
        await asyncio.sleep(15)  # let the app finish booting
        while True:
            try:
                out = await sync_all_students()
                if out.get("total_graded"):
                    log.info("grade_sync swept %d grades across %d students",
                             out["total_graded"], out["students"])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("grade_sync loop error")
            await asyncio.sleep(int(os.environ.get("GRADE_SYNC_INTERVAL", "3600")))

    grade_task = None
    if os.environ.get("GRADE_DAEMON", "1") != "0":
        grade_task = asyncio.create_task(_grade_loop())
        log.info("grade_sync daemon started")

    # Goal-alignment daemon — re-runs Qwen alignment of every onboarded
    # student's :LearningGoal nodes against their current coursework graph.
    # Daily by default; new concepts/skills land on the right goals without
    # requiring the student to re-save.
    async def _align_loop():
        from app.api.agency import _align_goals_to_graph
        await asyncio.sleep(60)  # let extractor + grade-sync go first
        while True:
            try:
                graph = get_student_graph("dummy@example.com")
                result = graph.query(
                    "MATCH (g:LearningGoal) "
                    "RETURN DISTINCT g.student_email AS email"
                )
                emails = [r[1] for r in result.result_set]
                aligned_total = edges_total = 0
                for email in emails:
                    try:
                        out = await _align_goals_to_graph(email)
                        aligned_total += out.get("goals_aligned", 0)
                        edges_total += out.get("edges", 0)
                    except Exception:
                        log.exception("align loop failed for %s", email)
                if emails:
                    log.info("agency_realign: %d students, %d goals, %d edges",
                             len(emails), aligned_total, edges_total)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("align loop error")
            await asyncio.sleep(int(os.environ.get("AGENCY_REALIGN_INTERVAL", "86400")))

    align_task = None
    if os.environ.get("AGENCY_DAEMON", "1") != "0":
        align_task = asyncio.create_task(_align_loop())
        log.info("agency_realign daemon started")

    # Calendar auto-scheduler daemon — re-runs the study-block scheduler
    # for every onboarded student on a recurring cadence so new
    # assignments + concept edges land in the calendar without the
    # student having to click "Auto-schedule" by hand.  Idempotent:
    # auto-source blocks are wiped and rewritten; manual edits survive.
    async def _schedule_loop():
        from app.sync.study_scheduler import auto_populate
        await asyncio.sleep(20)  # let the app finish booting
        while True:
            try:
                graph = get_student_graph("dummy@example.com")
                result = graph.query(
                    "MATCH (st:Student)-[:ENROLLED_IN]->(:LMSCourse) "
                    "RETURN DISTINCT st.email AS email"
                )
                emails = [r[1] for r in result.result_set]
                created_total = 0
                for email in emails:
                    try:
                        out = auto_populate(email)
                        created_total += int(out.get("created") or 0)
                    except Exception:
                        log.exception("auto_populate failed for %s", email)
                if emails:
                    log.info("study_scheduler swept %d students, %d blocks",
                             len(emails), created_total)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("study_scheduler loop error")
            await asyncio.sleep(int(os.environ.get("STUDY_SCHEDULER_INTERVAL", "3600")))

    schedule_task = None
    if os.environ.get("STUDY_SCHEDULER_DAEMON", "1") != "0":
        schedule_task = asyncio.create_task(_schedule_loop())
        log.info("study_scheduler daemon started")

    try:
        yield
    finally:
        for t in (extractor_task, grade_task, align_task, schedule_task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        # neo4j_driver.close() removed — per-student FalkorDB client manages its own pool.


app = FastAPI(
    title="Dio Platform",
    description="AI student assistant with semantic knowledge graph",
    version="0.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key)
app.mount("/static", StaticFiles(directory="app/templates/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(sync_router, prefix="/sync", tags=["sync"])
app.include_router(graph_router, prefix="/graph", tags=["graph"])
app.include_router(nudges_router, prefix="/nudges", tags=["nudges"])
app.include_router(chat_router, prefix="/api", tags=["chat"])
app.include_router(emails_router, prefix="/api", tags=["emails"])
app.include_router(portal_router, prefix="/api", tags=["portal"])
app.include_router(charts_router, prefix="/api", tags=["charts"])
app.include_router(alerts_router, prefix="/api", tags=["alerts"])
app.include_router(calendar_api_router, prefix="/api", tags=["calendar"])
app.include_router(gmail_actions_router, prefix="/api", tags=["gmail"])
app.include_router(profile_router, prefix="/api", tags=["profile"])
app.include_router(brightspace_router, prefix="/api", tags=["brightspace"])
app.include_router(lms_router, prefix="/api", tags=["lms"])
app.include_router(coach_router, prefix="/api", tags=["coach"])
app.include_router(dio_router, prefix="/api", tags=["dio"])
app.include_router(skills_router, prefix="/api", tags=["skills"])
app.include_router(agency_router, prefix="/api", tags=["agency"])
app.include_router(portfolio_router, prefix="/api", tags=["portfolio"])
# Anthropic-shaped proxy that forwards to local Qwen.  The agents service
# points its ANTHROPIC_BASE_URL here so no agent code has to change.
app.include_router(anthropic_shim_router, prefix="/anthropic-shim", tags=["llm"])
app.include_router(syllabus_router, prefix="/api", tags=["syllabus"])
# v5 semantic-layer surfaces — concepts, today brief, dock data
app.include_router(concepts_router, prefix="/api", tags=["concepts"])
app.include_router(today_router,    prefix="/api", tags=["today"])
app.include_router(threads_router,  prefix="/api", tags=["threads"])
app.include_router(homework_router, prefix="/api", tags=["homework"])
app.include_router(sync_api_router, prefix="/api", tags=["sync"])
app.include_router(initiative_router, prefix="/api", tags=["initiative"])


@app.get("/health")
async def health():
    return {"status": "ok", "service": "dio-platform"}


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if request.session.get("student_email"):
        return RedirectResponse("/dashboard")
    return templates.TemplateResponse("login.html", {"request": request})


@app.get("/study", response_class=HTMLResponse)
async def study(request: Request):
    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    # Look up student from Neo4j (single source of truth)
    student = await get_student_by_email(email)
    if not student:
        # Portal-login students may not be in the OAuth store — check Neo4j directly
        graph = get_student_graph(email)
        result = graph.query(
            "MATCH (st:Student {email: $email}) RETURN st.email AS email, st.name AS name, st.university_domain AS domain",
            {"email": email},
        )
        if result.result_set:
            r = result.result_set[0]
            student = {
                "email": email,
                "name": r[1] or email.split("@")[0],
                "domain": r[2] or "",
                "provider": "portal",
                "sync_status": "active",
            }

    if not student:
        request.session.clear()
        return RedirectResponse("/")

    # Name resolution: prefer a real name from the LMS profile (when the
    # CourseAgent's profile-fetch has landed it on the Student node) over
    # the email-prefix fallback. Order of preference:
    #   1. Mongo students.name           (set by OAuth flows that captured it)
    #   2. Student.profile_full_name     (LMS profile, when ingested)
    #   3. Student.profile_preferred_name
    #   4. Student.profile_first_name
    #   5. Student.name                  (legacy)
    #   6. email.split('@')[0]           (final, ugly but truthful)
    if not student.get("name"):
        try:
            g = get_student_graph(email)
            r = g.query(
                """
                MATCH (s:Student {email: $email})
                RETURN coalesce(s.profile_full_name, '')      AS full,
                       coalesce(s.profile_preferred_name, '') AS preferred,
                       coalesce(s.profile_first_name, '')     AS first,
                       coalesce(s.name, '')                   AS legacy
                """,
                {"email": email},
            )
            if r.result_set:
                full, preferred, first, legacy = r.result_set[0]
                resolved = (full or preferred or first or legacy or "").strip()
                if resolved:
                    student["name"] = resolved
        except Exception:
            # Non-fatal: fall through to email-prefix fallback below.
            pass
    if not student.get("name"):
        student["name"] = email.split("@")[0]

    courses = get_courses(email)
    upcoming = get_upcoming_deadlines(email, days=7)
    nudges = generate_nudges(email)

    response = templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "student": student,
            "sync_status": student.get("sync_status", "never_synced") or "never_synced",
            "courses": courses,
            "upcoming": upcoming,
            "nudges": nudges,
        },
    )
    # The dashboard inlines its JS, so any browser-cached copy will pin stale
    # behavior across deploys.  Tell the browser not to cache the HTML.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/overview", response_class=HTMLResponse)
async def overview(request: Request):
    """Notebook-dashboard facelift (the dio-dashboard.html comp), server-rendered
    against real student data. This is now the DEFAULT landing (/dashboard); /overview
    is kept as an alias. All interactive surfaces live in the study-layer SPA at /study,
    which this page links into. Sections without a live data source render honest empty
    states rather than fabricated values."""
    import html as _html
    from datetime import datetime, date, timedelta

    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    student = await get_student_by_email(email)
    if not student:
        try:
            g = get_student_graph(email)
            r = g.query(
                "MATCH (st:Student {email: $email}) RETURN st.email AS email, st.name AS name, st.university_domain AS domain",
                {"email": email},
            )
            if r.result_set:
                row = r.result_set[0]
                student = {"email": email, "name": row[1] or email.split("@")[0],
                           "domain": row[2] or "", "provider": "portal", "sync_status": "active"}
        except Exception:
            student = None
    if not student:
        request.session.clear()
        return RedirectResponse("/")
    # Name/school resolution — mirror the /dashboard route so the facelift shows the
    # real LMS profile name (not the email prefix) and the university domain.
    if not student.get("name") or student.get("name") == email.split("@")[0]:
        try:
            g = get_student_graph(email)
            r = g.query(
                """
                MATCH (s:Student {email: $email})
                RETURN coalesce(s.profile_full_name, '')      AS full,
                       coalesce(s.profile_preferred_name, '') AS preferred,
                       coalesce(s.profile_first_name, '')     AS first,
                       coalesce(s.name, '')                   AS legacy,
                       coalesce(s.university_domain, '')      AS domain
                """,
                {"email": email},
            )
            if r.result_set:
                full, preferred, first, legacy, domain = r.result_set[0]
                resolved = (full or preferred or first or legacy or "").strip()
                if resolved:
                    student["name"] = resolved
                if domain and not student.get("domain"):
                    student["domain"] = domain
        except Exception:
            pass
    if not student.get("name"):
        student["name"] = email.split("@")[0]

    # ── data sources (each fail-closed to an honest empty state, never a 500) ──
    try:
        # get_courses() wraps each row under a 'course' key (RETURN {...} AS course) —
        # unwrap to flat dicts so the template's c.name / c.code / c.assignments work.
        courses = [c.get("course", c) for c in get_courses(email)]
    except Exception:
        courses = []
    try:
        events_raw = get_calendar_events(email)
    except Exception:
        events_raw = []
    try:
        nudges = generate_nudges(email)
    except Exception:
        nudges = []
    try:
        from app.graph.queries import get_graph_stats
        emails_count = int(get_graph_stats(email).get("emails") or 0)
    except Exception:
        emails_count = 0

    # ── derive presentation values from real data only ──
    FUTURE_DAYS = 7
    OVERDUE_WINDOW_DAYS = 30  # recent past only; ignore ancient events in the overdue bucket

    def _parse(s):
        """Parse an ISO event timestamp to a NAIVE datetime in the box's local tz, so
        bucketing (vs date.today()) and display use one consistent reference frame."""
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is not None:
            try:
                dt = dt.astimezone()      # → local tz
            except Exception:
                pass
            dt = dt.replace(tzinfo=None)  # naive local
        return dt

    today = date.today()
    overdue_floor = today - timedelta(days=OVERDUE_WINDOW_DAYS)
    week_ceiling = today + timedelta(days=FUTURE_DAYS)
    work_overdue, work_today, work_week, events = [], [], [], []
    for ev in events_raw:
        dt = _parse(ev.get("start"))
        if dt is None:
            continue
        d = dt.date()
        if d < overdue_floor or d > week_ceiling:
            continue  # outside the [recent-overdue … this-week] window
        title = (ev.get("title") or "Untitled").strip()
        loc = (ev.get("location") or "").strip()
        timed = bool(dt.hour or dt.minute)
        if d < today:
            days_late = (today - d).days
            chip = f"{days_late}D LATE" if days_late > 1 else "1 DAY LATE"
            work_overdue.append({"title": title, "location": loc, "chip": chip})
        elif d == today:
            chip = dt.strftime("%-I:%M %p") if timed else "TODAY"
            work_today.append({"title": title, "location": loc, "chip": chip})
        else:
            chip = (dt.strftime("%a %-I:%M %p") if timed else dt.strftime("%a %b %-d")).upper()
            work_week.append({"title": title, "location": loc, "chip": chip})

        if d >= today:  # agenda card = today + this week only (no past)
            when = dt.strftime("%a %-I:%M %p") if timed else dt.strftime("%a %b %-d")
            low = title.lower()
            kind = "deadline" if any(k in low for k in (
                "due", "deadline", "quiz", "exam", "submit", "assignment", "test")) else "study"
            events.append({"title": title, "when": when, "sub": loc, "kind": kind})
    events = events[:6]
    upcoming_count = len(work_today) + len(work_week)

    # honest, data-grounded briefing (not fabricated prose) with the signature highlighter
    parts = []
    if work_overdue:
        n = len(work_overdue)
        parts.append(
            f'You have <mark class="hl stamp" style="animation-delay:.15s">{n} '
            f'{"items" if n != 1 else "item"} overdue</mark>.'
        )
    nearest = (work_today + work_week)
    if nearest:
        nt = _html.escape(nearest[0]["title"])
        chip = _html.escape(nearest[0]["chip"])
        parts.append(
            f'Next up: <mark class="hl" style="animation-delay:.45s">{nt}</mark> ({chip}).'
        )
    if courses:
        parts.append(
            f'<mark class="hl" style="animation-delay:.75s">{len(courses)} '
            f'{"courses" if len(courses) != 1 else "course"}</mark> synced from your LMS.'
        )
    if not parts:
        parts.append(
            "Nothing overdue and no deadlines in the next 7 days — open the study "
            "layer to sync your courses and calendar."
        )
    briefing_html = " ".join(parts)

    name = student["name"]
    first_name = name.split()[0] if name.split() else name
    initials = "".join(w[0] for w in name.split()[:2]).upper() or name[:2].upper()
    school = student.get("domain") or student.get("university_domain") or ""

    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")
    today_str = datetime.now().strftime("%a, %b %-d")

    response = templates.TemplateResponse(
        "overview.html",
        {
            "request": request,
            "student": student,
            "first_name": first_name,
            "initials": initials,
            "school": school,
            "greeting": greeting,
            "today_str": today_str,
            "sync_status": student.get("sync_status", "") or "",
            "courses": courses,
            "upcoming_count": upcoming_count,
            "nudges": nudges,
            "emails_count": emails_count,
            "ledger_open": upcoming_count,
            "ledger_overdue": len(work_overdue),
            "work_overdue": work_overdue,
            "work_today": work_today,
            "work_week": work_week,
            "events": events,
            "briefing_html": briefing_html,
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


async def _notebook_page_context(request: Request):
    """Shared sidebar/identity context for the server-rendered notebook pages
    (/overview, /calendar, /inbox). Returns a context dict, or a RedirectResponse
    when the session is missing/invalid (caller must return it as-is).

    Resolves the student (session → store → graph fallbacks), their display name,
    and the sidebar counters (courses, nudges, emails). Pure read; no mutation."""
    from datetime import datetime

    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")
    student = await get_student_by_email(email)
    if not student:
        try:
            g = get_student_graph(email)
            r = g.query(
                "MATCH (st:Student {email: $email}) RETURN st.email AS email, st.name AS name, st.university_domain AS domain",
                {"email": email},
            )
            if r.result_set:
                row = r.result_set[0]
                student = {"email": email, "name": row[1] or email.split("@")[0],
                           "domain": row[2] or "", "provider": "portal"}
        except Exception:
            student = None
    if not student:
        request.session.clear()
        return RedirectResponse("/")
    if not student.get("name") or student.get("name") == email.split("@")[0]:
        try:
            g = get_student_graph(email)
            r = g.query(
                """
                MATCH (s:Student {email: $email})
                RETURN coalesce(s.profile_full_name, '')      AS full,
                       coalesce(s.profile_preferred_name, '') AS preferred,
                       coalesce(s.profile_first_name, '')     AS first,
                       coalesce(s.name, '')                   AS legacy,
                       coalesce(s.university_domain, '')      AS domain
                """,
                {"email": email},
            )
            if r.result_set:
                full, preferred, first, legacy, domain = r.result_set[0]
                resolved = (full or preferred or first or legacy or "").strip()
                if resolved:
                    student["name"] = resolved
                if domain and not student.get("domain"):
                    student["domain"] = domain
        except Exception:
            pass
    if not student.get("name"):
        student["name"] = email.split("@")[0]

    try:
        courses = [c.get("course", c) for c in get_courses(email)]
    except Exception:
        courses = []
    try:
        nudges = generate_nudges(email)
    except Exception:
        nudges = []
    try:
        from app.graph.queries import get_graph_stats
        emails_count = int(get_graph_stats(email).get("emails") or 0)
    except Exception:
        emails_count = 0

    name = student["name"]
    first_name = name.split()[0] if name.split() else name
    initials = "".join(w[0] for w in name.split()[:2]).upper() or name[:2].upper()
    school = student.get("domain") or ""
    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")
    today_str = datetime.now().strftime("%a, %b %-d")
    return {
        "email": email, "request": request, "student": student,
        "first_name": first_name, "initials": initials, "school": school,
        "greeting": greeting, "today_str": today_str, "courses": courses,
        "nudges": nudges, "emails_count": emails_count,
    }


@app.get("/inbox", response_class=HTMLResponse)
async def inbox_page(request: Request, tier: str = "all"):
    """Server-rendered inbox in the notebook design system (sibling of /overview
    and /calendar), built from the real triaged :PortalEmail spine via
    emails.load_inbox(). Honest empty state when no mail has been synced yet.

    ``tier`` filters the list: all | urgent | high | normal."""
    from datetime import datetime, timezone

    ctx = await _notebook_page_context(request)
    if isinstance(ctx, RedirectResponse):
        return ctx

    from app.api.emails import load_inbox
    try:
        inbox = load_inbox(ctx["email"], limit=200)
    except Exception:
        inbox = {"urgent": [], "high": [], "normal": [], "totalCount": 0,
                 "totalUnread": 0, "urgentCount": 0, "highCount": 0,
                 "normalCount": 0, "byAccount": {}}

    tier = tier if tier in ("all", "urgent", "high", "normal") else "all"
    if tier == "all":
        messages = inbox["urgent"] + inbox["high"] + inbox["normal"]
    else:
        messages = inbox.get(tier, [])

    def _when(iso):
        if not iso:
            return ""
        try:
            dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        except Exception:
            return str(iso)[:16]
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        now = datetime.now()
        delta = now - dt
        if delta.days == 0 and now.date() == dt.date():
            return dt.strftime("%-I:%M %p")
        if delta.days < 7:
            return dt.strftime("%a")
        return dt.strftime("%b %-d")

    rows = []
    for m in messages:
        rows.append({
            "subject": m.get("subject") or "(no subject)",
            "from_name": m.get("fromName") or m.get("from") or "Unknown sender",
            "snippet": (m.get("summary") or m.get("snippet") or "").strip(),
            "when": _when(m.get("receivedAt")),
            "urgency": m.get("urgency") or "normal",
            "action": m.get("actionNeeded"),
            "is_read": bool(m.get("isRead")),
        })

    response = templates.TemplateResponse(
        "inbox.html",
        {
            **{k: v for k, v in ctx.items() if k != "email"},
            "messages": rows,
            "tier": tier,
            "total_count": inbox.get("totalCount", len(messages)),
            "unread_count": inbox.get("totalUnread", 0),
            "urgent_count": inbox.get("urgentCount", 0),
            "high_count": inbox.get("highCount", 0),
            "normal_count": inbox.get("normalCount", 0),
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request, level: str = "all"):
    """Server-rendered alerts in the notebook design system (sibling of /overview,
    /calendar, /inbox), built from the real :StudentAlert spine via
    alerts.load_alerts(). Honest empty state when the alert engine hasn't fired.

    ``level`` filters by priority: all | critical | high | normal | low."""
    from datetime import datetime

    ctx = await _notebook_page_context(request)
    if isinstance(ctx, RedirectResponse):
        return ctx

    from app.api.alerts import load_alerts
    try:
        all_alerts = load_alerts(ctx["email"], status=None, limit=200)
    except Exception:
        all_alerts = []

    PRIORITIES = ("critical", "high", "normal", "low")

    def _prio(a):
        p = (a.get("priority") or "normal").lower()
        return p if p in PRIORITIES else "normal"

    counts = {p: sum(1 for a in all_alerts if _prio(a) == p) for p in PRIORITIES}
    level = level if level in ("all",) + PRIORITIES else "all"
    shown = all_alerts if level == "all" else [a for a in all_alerts if _prio(a) == level]

    def _when(iso):
        if not iso:
            return ""
        try:
            dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        except Exception:
            return str(iso)[:16]
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        now = datetime.now()
        delta = now - dt
        if delta.days <= 0 and now.date() == dt.date():
            mins = max(0, int(delta.total_seconds() // 60))
            if mins < 60:
                return "just now" if mins < 1 else f"{mins}m ago"
            return f"{mins // 60}h ago"
        if delta.days < 7:
            return dt.strftime("%a")
        return dt.strftime("%b %-d")

    rows = []
    for a in shown:
        src = ""
        if a.get("email_from") or a.get("email_subject"):
            who = (a.get("email_from") or "").split("<")[0].strip().strip('"')
            src = (who or a.get("email_subject") or "").strip()
        rows.append({
            "title": a.get("title") or "Alert",
            "body": (a.get("body") or "").strip(),
            "priority": _prio(a),
            "type": (a.get("type") or a.get("entity_type") or "").replace("_", " ").strip(),
            "when": _when(a.get("created_at")),
            "is_new": (a.get("status") or "").lower() == "new",
            "source": src,
        })

    response = templates.TemplateResponse(
        "alerts.html",
        {
            **{k: v for k, v in ctx.items() if k != "email"},
            "alerts": rows,
            "level": level,
            "total_count": len(all_alerts),
            "new_count": sum(1 for a in all_alerts if (a.get("status") or "").lower() == "new"),
            "critical_count": counts["critical"],
            "high_count": counts["high"],
            "normal_count": counts["normal"],
            "low_count": counts["low"],
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/courses", response_class=HTMLResponse)
async def courses_page(request: Request):
    """Server-rendered course list in the notebook design system (sibling of
    /overview, /calendar, /inbox, /alerts), built from the real :LMSCourse spine
    (via get_courses in the shared context). Honest empty state when no courses
    have synced."""
    import re

    ctx = await _notebook_page_context(request)
    if isinstance(ctx, RedirectResponse):
        return ctx

    _SEASONS = {"FA": "Fall", "FALL": "Fall", "SP": "Spring", "SPRING": "Spring",
                "SU": "Summer", "SUMMER": "Summer", "WI": "Winter", "WINTER": "Winter"}

    def _term(code: str, name: str) -> str:
        blob = f"{code or ''} {name or ''}"
        m = re.search(r"\b(FALL|SPRING|SUMMER|WINTER|FA|SP|SU|WI)\s?_?'?(\d{2,4})\b", blob, re.I)
        if not m:
            return ""
        season = _SEASONS.get(m.group(1).upper(), "")
        yr = m.group(2)
        if len(yr) == 2:
            yr = "20" + yr
        return f"{season} {yr}".strip()

    cards = []
    for c in ctx.get("courses", []):
        name = (c.get("name") or c.get("code") or "Untitled course").strip()
        code = (c.get("code") or "").strip()
        cards.append({
            "name": name,
            "code": code,
            "term": _term(code, name),
            "assignments": int(c.get("assignments") or 0),
            "modules": int(c.get("modules") or 0),
            "initial": (name[:1] or "?").upper(),
        })
    cards.sort(key=lambda x: x["name"].lower())

    total_assignments = sum(c["assignments"] for c in cards)
    total_modules = sum(c["modules"] for c in cards)

    response = templates.TemplateResponse(
        "courses.html",
        {
            **{k: v for k, v in ctx.items() if k != "email"},
            "course_cards": cards,
            "course_count": len(cards),
            "total_assignments": total_assignments,
            "total_modules": total_modules,
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/coach", response_class=HTMLResponse)
async def coach_page(request: Request):
    """Server-rendered coaching dashboard in the notebook design system (sibling
    of /overview, /calendar, /inbox, /alerts, /courses). Three grounded views from
    the concept graph: grade-based weak spots, cross-course connections, and the
    most-covered core concepts. Each section has an honest empty/locked state."""
    ctx = await _notebook_page_context(request)
    if isinstance(ctx, RedirectResponse):
        return ctx
    email = ctx["email"]

    from app.api.coach import load_weaknesses, load_cross_course, load_top_concepts
    try:
        weaknesses = load_weaknesses(email, threshold=75.0, limit=12)
    except Exception:
        weaknesses = []
    try:
        connections = load_cross_course(email, min_courses=2, limit=18)
    except Exception:
        connections = []
    try:
        core = load_top_concepts(email, limit=18)
    except Exception:
        core = []

    weak_spots = [{
        "concept": w.get("concept") or "",
        "avg_pct": int(round(w.get("avg_pct") or 0)),
        "asg_count": int(w.get("asg_count") or 0),
        "course_count": int(w.get("course_count") or 0),
    } for w in weaknesses if w.get("concept")]

    connection_cards = [{
        "concept": c.get("concept") or "",
        "course_count": int(c.get("course_count") or 0),
        "courses": [t for t in (c.get("courses") or []) if t][:4],
        "mentions": int(c.get("mentions") or 0),
    } for c in connections if c.get("concept")]

    core_concepts = [{
        "concept": c.get("concept") or "",
        "course_count": int(c.get("course_count") or 0),
        "mentions": int(c.get("mentions") or 0),
    } for c in core if c.get("concept")]

    try:
        g = get_student_graph(email)
        cres = g.query("MATCH (c:Concept {student_email: $email}) RETURN count(c)", {"email": email})
        concept_total = int(cres.result_set[0][0]) if cres.result_set else len(core_concepts)
    except Exception:
        concept_total = len(core_concepts)

    response = templates.TemplateResponse(
        "coach.html",
        {
            **{k: v for k, v in ctx.items() if k != "email"},
            "weak_spots": weak_spots,
            "connections": connection_cards,
            "core_concepts": core_concepts,
            "has_grades": bool(weak_spots),
            "concept_total": concept_total,
            "connection_count": len(connection_cards),
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/assignments", response_class=HTMLResponse)
async def assignments_page(request: Request, show: str = "all"):
    """Server-rendered assignments in the notebook design system (sibling of the
    other notebook pages), built from the real :LMSAssignment spine grouped by
    course. ``show`` filters: all | dated | undated. Honest empty state."""
    from datetime import datetime, date

    ctx = await _notebook_page_context(request)
    if isinstance(ctx, RedirectResponse):
        return ctx

    from app.graph.queries import get_assignments
    try:
        raw = get_assignments(ctx["email"])
    except Exception:
        raw = []

    today = date.today()

    def _due(s):
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt

    show = show if show in ("all", "dated", "undated") else "all"

    dated_total = 0
    undated_total = 0
    by_course = {}
    order = []
    for a in raw:
        title = (a.get("title") or "Untitled assignment").strip()
        course = (a.get("course") or "Other").strip() or "Other"
        dt = _due(a.get("due_date"))
        if dt:
            dated_total += 1
        else:
            undated_total += 1
        if show == "dated" and not dt:
            continue
        if show == "undated" and dt:
            continue
        item = {
            "title": title,
            "due_label": dt.strftime("%a, %b %-d, %Y") if dt else "",
            "overdue": bool(dt and dt.date() < today),
            "upcoming": bool(dt and dt.date() >= today),
            "_sort": (0, dt) if dt else (1, None),
        }
        if course not in by_course:
            by_course[course] = []
            order.append(course)
        by_course[course].append(item)

    groups = []
    for course in sorted(order, key=lambda c: (c == "Other", c.lower())):
        items = by_course[course]
        items.sort(key=lambda x: (x["_sort"][0], x["_sort"][1] or datetime.max))
        for it in items:
            it.pop("_sort", None)
        groups.append({
            "course": course,
            "count": len(items),
            "overdue_count": sum(1 for it in items if it["overdue"]),
            "rows": items,
        })

    response = templates.TemplateResponse(
        "assignments.html",
        {
            **{k: v for k, v in ctx.items() if k != "email"},
            "groups": groups,
            "show": show,
            "total_count": len(raw),
            "dated_count": dated_total,
            "undated_count": undated_total,
            "shown_count": sum(g["count"] for g in groups),
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/calendar", response_class=HTMLResponse)
async def calendar_page(request: Request, offset: int = 0):
    """Weekly calendar in the notebook design system (same look as /overview),
    server-rendered from the real academic spine (LMS assignments + syllabus
    events + calendar events + golden-record deadlines). Replaces the old
    study-layer week view as the destination for the dashboard's "Calendar" link.

    ``offset`` shifts the anchored week (0 = current, -1 = last week, +1 = next),
    so the student can navigate to weeks that actually hold their data."""
    from datetime import datetime, date, timedelta

    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")
    student = await get_student_by_email(email)
    if not student:
        try:
            g = get_student_graph(email)
            r = g.query(
                "MATCH (st:Student {email: $email}) RETURN st.email AS email, st.name AS name, st.university_domain AS domain",
                {"email": email},
            )
            if r.result_set:
                row = r.result_set[0]
                student = {"email": email, "name": row[1] or email.split("@")[0],
                           "domain": row[2] or "", "provider": "portal"}
        except Exception:
            student = None
    if not student:
        request.session.clear()
        return RedirectResponse("/")
    if not student.get("name") or student.get("name") == email.split("@")[0]:
        try:
            g = get_student_graph(email)
            r = g.query(
                """
                MATCH (s:Student {email: $email})
                RETURN coalesce(s.profile_full_name, '')      AS full,
                       coalesce(s.profile_preferred_name, '') AS preferred,
                       coalesce(s.profile_first_name, '')     AS first,
                       coalesce(s.name, '')                   AS legacy,
                       coalesce(s.university_domain, '')      AS domain
                """,
                {"email": email},
            )
            if r.result_set:
                full, preferred, first, legacy, domain = r.result_set[0]
                resolved = (full or preferred or first or legacy or "").strip()
                if resolved:
                    student["name"] = resolved
                if domain and not student.get("domain"):
                    student["domain"] = domain
        except Exception:
            pass
    if not student.get("name"):
        student["name"] = email.split("@")[0]

    try:
        courses = [c.get("course", c) for c in get_courses(email)]
    except Exception:
        courses = []
    try:
        events_raw = get_calendar_week_items(email)
    except Exception:
        events_raw = []
    try:
        nudges = generate_nudges(email)
    except Exception:
        nudges = []
    try:
        from app.graph.queries import get_graph_stats
        emails_count = int(get_graph_stats(email).get("emails") or 0)
    except Exception:
        emails_count = 0

    def _parse(s):
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is not None:
            try:
                dt = dt.astimezone()
            except Exception:
                pass
            dt = dt.replace(tzinfo=None)
        return dt

    today = date.today()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=offset)
    week_days = [monday + timedelta(days=i) for i in range(7)]
    sunday = week_days[-1]
    by_day = {d: [] for d in week_days}
    flat_week = []
    for ev in events_raw:
        dt = _parse(ev.get("start"))
        if dt is None:
            continue
        d = dt.date()
        if d < monday or d > sunday:
            continue
        title = (ev.get("title") or "Untitled").strip()
        loc = (ev.get("location") or ev.get("course") or "").strip()
        # Trust the source's classification (assignment/deadline vs class/event);
        # fall back to keyword sniff only when the source didn't tag a kind.
        kind = ev.get("kind")
        if kind not in ("deadline", "study", "event"):
            low = title.lower()
            kind = "deadline" if any(k in low for k in (
                "due", "deadline", "quiz", "exam", "submit", "assignment", "test")) else "study"
        item = {"time": dt.strftime("%-I:%M %p") if (dt.hour or dt.minute) else "",
                "title": title, "sub": loc, "kind": kind, "_dt": dt}
        by_day[d].append(item)
        flat_week.append(item)

    DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    days = []
    for i, d in enumerate(week_days):
        days.append({
            "name": DOW[i], "num": d.strftime("%-d"),
            "is_today": d == today, "weekend": i >= 5,
            "events": sorted(by_day[d], key=lambda x: x["_dt"]),
        })

    upcoming_count = sum(1 for it in flat_week if it["_dt"].date() >= today)
    name = student["name"]
    first_name = name.split()[0] if name.split() else name
    initials = "".join(w[0] for w in name.split()[:2]).upper() or name[:2].upper()
    school = student.get("domain") or ""
    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")
    today_str = datetime.now().strftime("%a, %b %-d")
    week_title = f"Week of {monday.strftime('%b %-d')} – {sunday.strftime('%b %-d, %Y')}"
    if offset == 0:
        week_rel = "This week"
    elif offset == -1:
        week_rel = "Last week"
    elif offset == 1:
        week_rel = "Next week"
    elif offset < 0:
        week_rel = f"{-offset} weeks ago"
    else:
        week_rel = f"In {offset} weeks"

    response = templates.TemplateResponse(
        "calendar.html",
        {
            "request": request, "student": student, "first_name": first_name,
            "initials": initials, "school": school, "greeting": greeting,
            "today_str": today_str, "courses": courses, "nudges": nudges,
            "emails_count": emails_count, "upcoming_count": upcoming_count,
            "events": flat_week, "days": days, "week_title": week_title,
            "week_rel": week_rel, "offset": offset,
            "prev_offset": offset - 1, "next_offset": offset + 1,
            "is_current_week": offset == 0,
        },
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response
