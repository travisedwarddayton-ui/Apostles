"""Auth routes: login, OAuth callbacks, logout."""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.student import Student
from app.models.university import University
from app.auth import microsoft, google
from app.auth.detect import detect_provider

router = APIRouter()


@router.get("/login/{domain}")
async def login(domain: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Initiate OAuth flow for a university domain."""
    # Check if university exists, create if not
    result = await db.execute(select(University).where(University.domain == domain))
    university = result.scalar_one_or_none()

    if not university:
        provider = detect_provider(domain)
        if not provider:
            raise HTTPException(
                status_code=400,
                detail=f"Could not detect email provider for {domain}. "
                "University must use Microsoft 365 or Google Workspace.",
            )
        university = University(
            name=domain.split(".")[0].title(),
            domain=domain,
            provider=provider,
        )
        db.add(university)
        await db.commit()
        await db.refresh(university)

    # Generate state token (ties callback to this session)
    state = f"{university.id}:{uuid.uuid4().hex}"
    request.session["oauth_state"] = state

    if university.provider == "microsoft":
        auth_url = microsoft.get_auth_url(state)
    else:
        auth_url = google.get_auth_url(state)

    return RedirectResponse(auth_url)


@router.get("/callback/microsoft")
async def callback_microsoft(
    code: str, state: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """Handle Microsoft OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    university_id = uuid.UUID(state.split(":")[0])

    # Exchange code for tokens
    tokens = await microsoft.exchange_code(code)
    access_token = tokens["access_token"]
    refresh_token = tokens.get("refresh_token")
    expires_in = tokens.get("expires_in", 3600)

    # Get user profile
    profile = await microsoft.get_user_profile(access_token)
    email = profile.get("mail") or profile.get("userPrincipalName")
    name = profile.get("displayName", email.split("@")[0])

    # Create or update student
    student = await _upsert_student(
        db, email, name, university_id, access_token, refresh_token, expires_in
    )

    # Set session
    request.session["student_id"] = str(student.id)
    request.session.pop("oauth_state", None)

    return RedirectResponse("/dashboard")


@router.get("/callback/google")
async def callback_google(
    code: str, state: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """Handle Google OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    university_id = uuid.UUID(state.split(":")[0])

    # Exchange code for tokens
    tokens = await google.exchange_code(code)
    access_token = tokens["access_token"]
    refresh_token = tokens.get("refresh_token")
    expires_in = tokens.get("expires_in", 3600)

    # Get user profile
    profile = await google.get_user_profile(access_token)
    email = profile["email"]
    name = profile.get("name", email.split("@")[0])

    # Create or update student
    student = await _upsert_student(
        db, email, name, university_id, access_token, refresh_token, expires_in
    )

    # Set session
    request.session["student_id"] = str(student.id)
    request.session.pop("oauth_state", None)

    return RedirectResponse("/dashboard")


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")


async def _upsert_student(
    db: AsyncSession,
    email: str,
    name: str,
    university_id: uuid.UUID,
    access_token: str,
    refresh_token: str | None,
    expires_in: int,
) -> Student:
    """Create or update a student record."""
    result = await db.execute(select(Student).where(Student.email == email))
    student = result.scalar_one_or_none()

    now = datetime.now(timezone.utc)
    token_expires = datetime.fromtimestamp(
        now.timestamp() + expires_in, tz=timezone.utc
    )

    if student:
        student.name = name
        student.access_token = access_token
        if refresh_token:
            student.refresh_token = refresh_token
        student.token_expires_at = token_expires
    else:
        student = Student(
            email=email,
            name=name,
            university_id=university_id,
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires,
        )
        db.add(student)

    await db.commit()
    await db.refresh(student)
    return student
