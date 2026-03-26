from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.auth.router import router as auth_router
from app.sync.router import router as sync_router
from app.graph.router import router as graph_router
from app.nudges.router import router as nudges_router
from app.neo4j_driver import neo4j_driver
from app.config import settings
from app.store import get_student_by_email
from app.graph.queries import get_courses, get_upcoming_deadlines
from app.nudges.engine import generate_nudges


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    neo4j_driver.close()


app = FastAPI(
    title="Dio Platform",
    description="Semantic knowledge graph from email + calendar",
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(SessionMiddleware, secret_key=settings.secret_key)
app.mount("/static", StaticFiles(directory="app/templates/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(sync_router, prefix="/sync", tags=["sync"])
app.include_router(graph_router, prefix="/graph", tags=["graph"])
app.include_router(nudges_router, prefix="/nudges", tags=["nudges"])


@app.get("/health")
async def health():
    return {"status": "ok", "service": "dio-platform"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if request.session.get("student_email"):
        return RedirectResponse("/dashboard")
    return templates.TemplateResponse("login.html", {"request": request})


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    student = get_student_by_email(email)
    if not student:
        request.session.clear()
        return RedirectResponse("/")

    courses = get_courses(email)
    upcoming = get_upcoming_deadlines(email, days=7)
    nudges = generate_nudges(email)

    return templates.TemplateResponse(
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
