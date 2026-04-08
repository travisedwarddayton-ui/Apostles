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
from app.api.canvas import router as canvas_router
from app.neo4j_driver import neo4j_driver
from app.mongo import close_mongo, get_mongo_db
from app.config import settings
from app.store import get_student_by_email
from app.graph.queries import get_courses, get_upcoming_deadlines
from app.nudges.engine import generate_nudges


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Run schema migrations on startup
    try:
        from app.schema.migrate import run_migrations
        run_migrations()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Migration warning: {e}")
    yield
    neo4j_driver.close()
    await close_mongo()


app = FastAPI(
    title="Dio Platform",
    description="AI student assistant with semantic knowledge graph",
    version="0.3.0",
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
app.include_router(canvas_router, prefix="/api", tags=["canvas"])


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


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    # Try MongoDB first (portal-based login), fall back to Neo4j (OAuth login)
    student = None
    db = get_mongo_db()
    mongo_profile = await db.student_profiles.find_one({"email": email})
    if mongo_profile:
        student = {
            "email": email,
            "name": mongo_profile.get("username", email.split("@")[0]),
            "domain": mongo_profile.get("university_domain", ""),
            "provider": "portal",
            "sync_status": "active",
        }
    else:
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
