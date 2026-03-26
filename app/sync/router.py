"""Sync routes: trigger sync, check status."""

from fastapi import APIRouter, HTTPException, Request

from app.store import get_student_by_email

router = APIRouter()


def get_current_student(request: Request) -> dict:
    """Get the currently logged-in student from session."""
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(status_code=401, detail="Student not found")
    return student


@router.get("/status")
async def sync_status(request: Request):
    student = get_current_student(request)
    return {
        "email": student["email"],
        "last_sync": student.get("last_sync_at"),
        "status": student.get("sync_status", "never_synced"),
    }


@router.post("/trigger")
async def trigger_sync(request: Request):
    student = get_current_student(request)
    from app.sync.run import run_sync_for_student
    await run_sync_for_student(student["email"])
    return {"status": "sync_complete"}
