"""Nudge routes."""

from fastapi import APIRouter, Request

from app.sync.router import get_current_student
from app.nudges.engine import generate_nudges

router = APIRouter()


@router.get("/current")
async def current_nudges(request: Request):
    student = get_current_student(request)
    return generate_nudges(student["email"])
