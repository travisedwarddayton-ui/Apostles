"""Graph routes: semantic search, DAG, stats."""

from fastapi import APIRouter, Request

from app.sync.router import get_current_student
from app.graph import queries

router = APIRouter()


@router.get("/search")
async def search(request: Request, q: str, limit: int = 10):
    """Semantic search across emails by meaning."""
    student = get_current_student(request)
    return queries.semantic_search(student["email"], q, limit)


@router.get("/similar")
async def similar(request: Request, subject: str, limit: int = 5):
    """Find emails semantically similar to a given one."""
    student = get_current_student(request)
    return queries.find_similar_emails(student["email"], subject, limit)


@router.get("/dag")
async def student_dag(request: Request):
    student = get_current_student(request)
    return queries.get_student_dag(student["email"])


@router.get("/stats")
async def graph_stats(request: Request):
    student = get_current_student(request)
    return queries.get_graph_stats(student["email"])


@router.get("/contacts")
async def top_contacts(request: Request):
    student = get_current_student(request)
    return queries.get_top_contacts(student["email"])


@router.get("/courses")
async def courses(request: Request):
    student = get_current_student(request)
    return queries.get_courses(student["email"])


@router.get("/upcoming")
async def upcoming(request: Request, days: int = 7):
    student = get_current_student(request)
    return queries.get_upcoming_deadlines(student["email"], days)
