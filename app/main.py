import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.auth.router import router as auth_router
from app.sync.router import router as sync_router
from app.graph.router import router as graph_router
from app.nudges.router import router as nudges_router
from app.database import engine, Base, async_session
from app.neo4j_driver import neo4j_driver
from app.config import settings
from app.models.student import Student
from app.models.sync_state import SyncState
from app.graph.queries import get_courses, get_upcoming_deadlines
from app.nudges.engine import generate_nudges


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: create tables (dev only — use alembic in prod)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    # Shutdown
    await engine.dispose()
    neo4j_driver.close()


app = FastAPI(
    title="Dio Platform",
    description="AI-powered student life management via email + calendar sync",
    version="0.1.0",
    lifespan=lifespan,
)

# Session middleware (cookie-based sessions for OAuth state + login)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key)

# Static files + templates
app.mount("/static", StaticFiles(directory="app/templates/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

# Routers
app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(sync_router, prefix="/sync", tags=["sync"])
app.include_router(graph_router, prefix="/graph", tags=["graph"])
app.include_router(nudges_router, prefix="/nudges", tags=["nudges"])


@app.get("/health")
async def health():
    return {"status": "ok", "service": "dio-platform"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    # If already logged in, redirect to dashboard
    if request.session.get("student_id"):
        return RedirectResponse("/dashboard")
    return templates.TemplateResponse("login.html", {"request": request})


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    student_id = request.session.get("student_id")
    if not student_id:
        return RedirectResponse("/")

    async with async_session() as db:
        result = await db.execute(
            select(Student).where(Student.id == uuid.UUID(student_id))
        )
        student = result.scalar_one_or_none()
        if not student:
            request.session.clear()
            return RedirectResponse("/")

        # Get sync state
        state_result = await db.execute(
            select(SyncState).where(SyncState.student_id == student.id)
        )
        sync_state = state_result.scalar_one_or_none()

    # Get graph data for template
    sid = str(student.id)
    courses = get_courses(sid)
    upcoming = get_upcoming_deadlines(sid, days=7)
    nudges = generate_nudges(sid)

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "student": student,
            "sync_status": sync_state.status if sync_state else "never_synced",
            "courses": courses,
            "upcoming": upcoming,
            "nudges": nudges,
        },
    )
