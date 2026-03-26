"""Parse synced email + calendar data and build the Neo4j knowledge graph."""

import re
import logging

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)

# Common course code pattern: MATH-201, BIO 110, CS101, etc.
COURSE_PATTERN = re.compile(
    r"\b([A-Z]{2,5})[\s\-_]?(\d{3,4}[A-Z]?)\b"
)

# Assignment/exam keywords in email subjects
ASSIGNMENT_KEYWORDS = [
    "assignment", "homework", "hw", "project", "lab", "quiz",
    "due", "submit", "submission", "uploaded", "graded",
]
EXAM_KEYWORDS = [
    "exam", "midterm", "final", "test", "assessment",
]
GRADE_KEYWORDS = [
    "grade", "score", "graded", "points", "feedback",
]


def build_graph_from_sync(
    student_id: str,
    university_domain: str,
    emails: list[dict],
    calendar_events: list[dict],
):
    """Parse raw sync data and create/update Neo4j nodes and edges."""
    driver = get_neo4j()

    with driver.session() as session:
        # Ensure student + university nodes exist
        session.run(
            """
            MERGE (u:University {domain: $domain})
            MERGE (s:Student {id: $student_id})
            MERGE (s)-[:ATTENDS]->(u)
            """,
            domain=university_domain,
            student_id=student_id,
        )

        # Process calendar events
        _process_calendar_events(session, student_id, calendar_events)

        # Process emails
        _process_emails(session, student_id, emails)

        # Build dependency edges between assignments and exams
        _build_dependency_edges(session, student_id)


def _process_calendar_events(session, student_id: str, events: list[dict]):
    """Parse calendar events into Course, ClassSession, Assignment, Exam nodes."""
    for event in events:
        subject = _extract_subject(event)
        if not subject:
            continue

        start = _extract_start(event)
        end = _extract_end(event)
        location = _extract_location(event)
        is_recurring = _is_recurring(event)

        # Try to extract a course code
        course_match = COURSE_PATTERN.search(subject)

        if course_match:
            course_code = f"{course_match.group(1)}-{course_match.group(2)}"

            # Create/merge course node
            session.run(
                """
                MERGE (c:Course {code: $code, student_id: $student_id})
                ON CREATE SET c.name = $subject
                WITH c
                MATCH (s:Student {id: $student_id})
                MERGE (s)-[:ENROLLED_IN]->(c)
                """,
                code=course_code,
                student_id=student_id,
                subject=subject,
            )

            if is_recurring:
                # Recurring event = class session
                session.run(
                    """
                    MATCH (c:Course {code: $code, student_id: $student_id})
                    MERGE (cs:ClassSession {
                        start: $start, course_code: $code, student_id: $student_id
                    })
                    ON CREATE SET cs.end = $end, cs.location = $location, cs.title = $subject
                    MERGE (c)-[:HAS_SESSION]->(cs)
                    """,
                    code=course_code,
                    student_id=student_id,
                    start=start,
                    end=end,
                    location=location,
                    subject=subject,
                )
            else:
                # One-off event — check if it's an exam or assignment
                subject_lower = subject.lower()
                if any(kw in subject_lower for kw in EXAM_KEYWORDS):
                    session.run(
                        """
                        MATCH (c:Course {code: $code, student_id: $student_id})
                        MERGE (e:Exam {title: $title, date: $start, student_id: $student_id})
                        MERGE (c)-[:HAS_EXAM]->(e)
                        """,
                        code=course_code,
                        student_id=student_id,
                        title=subject,
                        start=start,
                    )
                elif any(kw in subject_lower for kw in ASSIGNMENT_KEYWORDS):
                    session.run(
                        """
                        MATCH (c:Course {code: $code, student_id: $student_id})
                        MERGE (a:Assignment {title: $title, due_date: $start, student_id: $student_id})
                        MERGE (c)-[:HAS_ASSIGNMENT]->(a)
                        """,
                        code=course_code,
                        student_id=student_id,
                        title=subject,
                        start=start,
                    )
        else:
            # Generic calendar event (not course-related)
            session.run(
                """
                MATCH (s:Student {id: $student_id})
                MERGE (ev:CalendarEvent {title: $title, start: $start, student_id: $student_id})
                ON CREATE SET ev.end = $end, ev.location = $location
                MERGE (s)-[:HAS_EVENT]->(ev)
                """,
                student_id=student_id,
                title=subject,
                start=start,
                end=end,
                location=location,
            )


def _process_emails(session, student_id: str, emails: list[dict]):
    """Parse emails for LMS notifications → enrich course/assignment/exam nodes."""
    for email in emails:
        subject = _extract_email_subject(email)
        if not subject:
            continue

        from_addr = _extract_email_from(email)
        date = _extract_email_date(email)
        subject_lower = subject.lower()

        # Try to link to a course
        course_match = COURSE_PATTERN.search(subject)
        course_code = (
            f"{course_match.group(1)}-{course_match.group(2)}" if course_match else None
        )

        # Check if this is an LMS notification
        is_lms = any(
            domain in (from_addr or "").lower()
            for domain in [
                "instructure.com",  # Canvas
                "blackboard.com",
                "schoology.com",
                "notifications",
                "noreply",
            ]
        )

        if not is_lms and not course_code:
            continue

        # Create email thread node
        session.run(
            """
            MATCH (s:Student {id: $student_id})
            MERGE (et:EmailThread {subject: $subject, date: $date, student_id: $student_id})
            ON CREATE SET et.from_addr = $from_addr,
                          et.parsed_type = $parsed_type
            """,
            student_id=student_id,
            subject=subject,
            date=date,
            from_addr=from_addr,
            parsed_type=_classify_email(subject_lower),
        )

        # Link to course if detected
        if course_code:
            session.run(
                """
                MATCH (et:EmailThread {subject: $subject, date: $date, student_id: $sid})
                MATCH (c:Course {code: $code, student_id: $sid})
                MERGE (et)-[:ABOUT]->(c)
                """,
                subject=subject,
                date=date,
                sid=student_id,
                code=course_code,
            )

        # Create assignment/exam nodes from email if they don't exist
        if course_code and any(kw in subject_lower for kw in ASSIGNMENT_KEYWORDS):
            session.run(
                """
                MATCH (c:Course {code: $code, student_id: $sid})
                MERGE (a:Assignment {title: $title, student_id: $sid})
                ON CREATE SET a.due_date = $date, a.source = 'email'
                MERGE (c)-[:HAS_ASSIGNMENT]->(a)
                """,
                code=course_code,
                sid=student_id,
                title=subject,
                date=date,
            )

        if course_code and any(kw in subject_lower for kw in EXAM_KEYWORDS):
            session.run(
                """
                MATCH (c:Course {code: $code, student_id: $sid})
                MERGE (e:Exam {title: $title, student_id: $sid})
                ON CREATE SET e.date = $date, e.source = 'email'
                MERGE (c)-[:HAS_EXAM]->(e)
                """,
                code=course_code,
                sid=student_id,
                title=subject,
                date=date,
            )


def _build_dependency_edges(session, student_id: str):
    """Create DUE_BEFORE edges: assignments due before exams in the same course."""
    session.run(
        """
        MATCH (c:Course {student_id: $sid})-[:HAS_ASSIGNMENT]->(a:Assignment)
        MATCH (c)-[:HAS_EXAM]->(e:Exam)
        WHERE a.due_date IS NOT NULL AND e.date IS NOT NULL
          AND a.due_date < e.date
        MERGE (a)-[:DUE_BEFORE]->(e)
        """,
        sid=student_id,
    )

    # Sequential assignments in same course (by due date)
    session.run(
        """
        MATCH (c:Course {student_id: $sid})-[:HAS_ASSIGNMENT]->(a1:Assignment)
        MATCH (c)-[:HAS_ASSIGNMENT]->(a2:Assignment)
        WHERE a1 <> a2
          AND a1.due_date IS NOT NULL AND a2.due_date IS NOT NULL
          AND a1.due_date < a2.due_date
          AND NOT EXISTS {
            MATCH (c)-[:HAS_ASSIGNMENT]->(amid:Assignment)
            WHERE amid.due_date > a1.due_date AND amid.due_date < a2.due_date
          }
        MERGE (a1)-[:DEPENDS_ON]->(a2)
        """,
        sid=student_id,
    )


# --- Helpers to normalize Microsoft Graph vs Gmail response formats ---

def _extract_subject(event: dict) -> str | None:
    return event.get("subject") or event.get("summary")


def _extract_start(event: dict) -> str | None:
    start = event.get("start")
    if isinstance(start, dict):
        return start.get("dateTime") or start.get("date")
    return start


def _extract_end(event: dict) -> str | None:
    end = event.get("end")
    if isinstance(end, dict):
        return end.get("dateTime") or end.get("date")
    return end


def _extract_location(event: dict) -> str | None:
    loc = event.get("location")
    if isinstance(loc, dict):
        return loc.get("displayName")
    return loc


def _is_recurring(event: dict) -> bool:
    return bool(event.get("recurrence") or event.get("recurringEventId"))


def _extract_email_subject(email: dict) -> str | None:
    # Microsoft Graph format
    if "subject" in email:
        return email["subject"]
    # Gmail format (headers)
    for header in email.get("payload", {}).get("headers", []):
        if header["name"].lower() == "subject":
            return header["value"]
    return None


def _extract_email_from(email: dict) -> str | None:
    # Microsoft Graph
    from_field = email.get("from", {})
    if isinstance(from_field, dict):
        return from_field.get("emailAddress", {}).get("address")
    # Gmail
    for header in email.get("payload", {}).get("headers", []):
        if header["name"].lower() == "from":
            return header["value"]
    return None


def _extract_email_date(email: dict) -> str | None:
    return email.get("receivedDateTime") or email.get("internalDate")


def _classify_email(subject_lower: str) -> str:
    if any(kw in subject_lower for kw in GRADE_KEYWORDS):
        return "grade"
    if any(kw in subject_lower for kw in EXAM_KEYWORDS):
        return "exam"
    if any(kw in subject_lower for kw in ASSIGNMENT_KEYWORDS):
        return "assignment"
    return "general"
