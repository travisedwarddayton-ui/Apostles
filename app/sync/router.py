"""Sync routes: trigger sync, check status."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.student import Student
from app.models.sync_state import SyncState

router = APIRouter()


async def get_current_student(
    request: Request, db: AsyncSession = Depends(get_db)
) -> Student:
    """Get the currently logged-in student from session."""
    student_id = request.session.get("student_id")
    if not student_id:
        raise HTTPException(status_code=401, detail="Not logged in")
    result = await db.execute(
        select(Student).where(Student.id == uuid.UUID(student_id))
    )
    student = result.scalar_one_or_none()
    if not student:
        raise HTTPException(status_code=401, detail="Student not found")
    return student


@router.get("/status")
async def sync_status(
    student: Student = Depends(get_current_student),
    db: AsyncSession = Depends(get_db),
):
    """Get sync status for the current student."""
    result = await db.execute(
        select(SyncState).where(SyncState.student_id == student.id)
    )
    state = result.scalar_one_or_none()

    return {
        "student_email": student.email,
        "last_sync": student.last_sync_at.isoformat() if student.last_sync_at else None,
        "status": state.status if state else "never_synced",
        "last_email_sync": (
            state.last_email_sync.isoformat() if state and state.last_email_sync else None
        ),
        "last_calendar_sync": (
            state.last_calendar_sync.isoformat()
            if state and state.last_calendar_sync
            else None
        ),
    }


@router.post("/trigger")
async def trigger_sync(
    student: Student = Depends(get_current_student),
    db: AsyncSession = Depends(get_db),
):
    """Manually trigger a sync for the current student."""
    # In production this enqueues a background job via ARQ/Redis.
    # For POC, we run it inline.
    from app.sync.run import run_sync_for_student

    await run_sync_for_student(student.id, db)
    return {"status": "sync_complete"}
