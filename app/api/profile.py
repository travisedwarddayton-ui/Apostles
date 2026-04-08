"""Student Profile API — structured personal info for form auto-fill.

Stored in MongoDB. Each field is optional but accumulates over time as the
agent learns more about the student (extracted from emails or asked directly).
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.mongo import get_mongo_db


def get_session_email(request: Request) -> str:
    """Get email from header (service-to-service) or session."""
    header = request.headers.get("X-Student-Email")
    if header:
        return header
    email = request.session.get("student_email")
    if not email:
        from fastapi import HTTPException
        raise HTTPException(401, "Not authenticated")
    return email

logger = logging.getLogger(__name__)
router = APIRouter()


class StudentProfile(BaseModel):
    # Identity
    full_name: str | None = None
    preferred_name: str | None = None
    student_id: str | None = None
    date_of_birth: str | None = None
    pronouns: str | None = None

    # Contact
    phone: str | None = None
    secondary_email: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None

    # Emergency
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    emergency_contact_relationship: str | None = None

    # Academic
    program: str | None = None
    major: str | None = None
    expected_graduation: str | None = None
    enrollment_status: str | None = None  # full_time, part_time
    advisor_name: str | None = None
    advisor_email: str | None = None
    mentor_name: str | None = None
    mentor_email: str | None = None

    # Financial
    fafsa_id: str | None = None

    # Preferences
    timezone: str | None = "UTC"


@router.get("/profile")
async def get_profile(request: Request):
    """Get the current student's profile."""
    email = get_session_email(request)
    db = get_mongo_db()
    doc = await db.student_profiles.find_one({"email": email})
    if not doc:
        return {"email": email, "profile": {}}
    doc.pop("_id", None)
    return {"email": email, "profile": doc.get("profile", {}), "updated_at": doc.get("updated_at")}


@router.post("/profile")
async def update_profile(request: Request, profile: StudentProfile):
    """Update student profile fields. Only sets provided fields."""
    email = get_session_email(request)
    db = get_mongo_db()

    # Only include non-null fields
    profile_dict = {k: v for k, v in profile.model_dump().items() if v is not None}

    if not profile_dict:
        return {"ok": False, "error": "No fields provided"}

    update = {"$set": {f"profile.{k}": v for k, v in profile_dict.items()}}
    update["$set"]["updated_at"] = datetime.now(timezone.utc)
    update["$set"]["email"] = email

    await db.student_profiles.update_one(
        {"email": email}, update, upsert=True,
    )

    return {"ok": True, "fields_updated": list(profile_dict.keys())}


@router.post("/profile/autofill")
async def autofill_form(request: Request, body: dict):
    """Auto-fill form fields from the student profile.

    Body: {"fields": ["full_name", "phone", "address_line1", ...]}
    Returns: {"full_name": "Travis Dayton", "phone": "555-1234", ...}
    """
    email = get_session_email(request)
    db = get_mongo_db()
    doc = await db.student_profiles.find_one({"email": email})

    if not doc or "profile" not in doc:
        return {"filled": {}, "missing": body.get("fields", [])}

    profile = doc["profile"]
    requested = body.get("fields", [])

    filled = {}
    missing = []
    for field in requested:
        # Try exact match first
        if field in profile and profile[field]:
            filled[field] = profile[field]
            continue

        # Try fuzzy matching
        normalized = field.lower().replace(" ", "_").replace("-", "_")
        if normalized in profile and profile[normalized]:
            filled[field] = profile[normalized]
            continue

        # Common aliases
        aliases = {
            "name": "full_name",
            "first_name": "full_name",  # we'll split below
            "last_name": "full_name",
            "email": "email",
            "phone_number": "phone",
            "telephone": "phone",
            "street": "address_line1",
            "address": "address_line1",
            "zip": "postal_code",
            "zipcode": "postal_code",
            "zip_code": "postal_code",
        }
        if normalized in aliases:
            target = aliases[normalized]
            if target == "email":
                filled[field] = email
                continue
            if target in profile and profile[target]:
                # Special handling for first/last name split
                if normalized == "first_name":
                    filled[field] = profile[target].split()[0]
                elif normalized == "last_name":
                    parts = profile[target].split()
                    filled[field] = parts[-1] if len(parts) > 1 else ""
                else:
                    filled[field] = profile[target]
                continue

        missing.append(field)

    return {"filled": filled, "missing": missing}
