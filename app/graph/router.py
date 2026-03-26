"""Graph routes: DAG data, critical path, conflicts."""

from fastapi import APIRouter, Depends

from app.sync.router import get_current_student
from app.models.student import Student
from app.graph import queries

router = APIRouter()


@router.get("/dag")
async def student_dag(student: Student = Depends(get_current_student)):
    """Get the full knowledge graph for the current student."""
    return queries.get_student_dag(str(student.id))


@router.get("/critical-path")
async def critical_path(student: Student = Depends(get_current_student)):
    """Get the critical path (longest dependency chain, soonest deadline)."""
    return queries.get_critical_path(str(student.id))


@router.get("/conflicts")
async def conflicts(student: Student = Depends(get_current_student)):
    """Get all time conflicts in the student's schedule."""
    return queries.get_conflicts(str(student.id))


@router.get("/upcoming")
async def upcoming(student: Student = Depends(get_current_student), days: int = 7):
    """Get upcoming deadlines within N days."""
    return queries.get_upcoming_deadlines(str(student.id), days)


@router.get("/courses")
async def courses(student: Student = Depends(get_current_student)):
    """Get all courses with assignment/exam counts."""
    return queries.get_courses(str(student.id))
