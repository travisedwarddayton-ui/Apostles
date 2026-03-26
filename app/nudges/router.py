"""Nudge routes: get current nudges."""

from fastapi import APIRouter, Depends

from app.sync.router import get_current_student
from app.models.student import Student
from app.nudges.engine import generate_nudges

router = APIRouter()


@router.get("/current")
async def current_nudges(student: Student = Depends(get_current_student)):
    """Get AI-generated study nudges for the current student."""
    return generate_nudges(str(student.id))
