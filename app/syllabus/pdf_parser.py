"""Syllabus PDF parser — extracts structured data from downloaded PDFs.

Uses pdfplumber for text extraction, then Claude for structured parsing.
Output: course topics, weekly schedule, assignments, grading, textbooks.
"""

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

import httpx
import pdfplumber
from pydantic import BaseModel

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = "claude-sonnet-4-20250514"
API_URL = "https://api.anthropic.com/v1/messages"

DATA_DIR = Path("/tmp/dio-nyu-syllabi/pdfs")
DATA_DIR.mkdir(parents=True, exist_ok=True)


# --- Pydantic models for parsed syllabus ---

class WeeklyTopic(BaseModel):
    week: int
    topic: str
    readings: Optional[str] = None

class Assignment(BaseModel):
    name: str
    type: str  # "homework" | "project" | "exam" | "paper" | "presentation" | "quiz"
    weight: Optional[float] = None  # percentage of grade
    due_date: Optional[str] = None

class ParsedSyllabus(BaseModel):
    course_code: str
    course_title: str
    instructor: Optional[str] = None
    term: Optional[str] = None
    description: Optional[str] = None
    learning_objectives: list[str] = []
    weekly_topics: list[WeeklyTopic] = []
    assignments: list[Assignment] = []
    grading_breakdown: dict[str, float] = {}  # {"Midterm": 25.0, "Final": 35.0}
    textbooks: list[str] = []
    prerequisites: list[str] = []
    office_hours: Optional[str] = None
    topics_covered: list[str] = []  # flat list for DAG building


def extract_text_from_pdf(pdf_path: str) -> str:
    """Extract all text from a PDF using pdfplumber."""
    text = ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n\n"
    except Exception as e:
        logger.error(f"PDF extraction failed for {pdf_path}: {e}")
    return text


async def parse_syllabus_pdf(pdf_path: str, course_code: str = "") -> Optional[ParsedSyllabus]:
    """Parse a syllabus PDF into structured data using pdfplumber + Claude."""
    text = extract_text_from_pdf(pdf_path)
    if not text or len(text) < 100:
        logger.warning(f"PDF too short or empty: {pdf_path}")
        return None

    # Truncate to ~8K chars for Claude (most syllabi are 3-15 pages)
    text_truncated = text[:8000]

    if not ANTHROPIC_API_KEY:
        logger.warning("No ANTHROPIC_API_KEY — returning text-only extraction")
        return _basic_extraction(text_truncated, course_code)

    # Send to Claude for structured extraction
    prompt = f"""Parse this university syllabus and extract structured data. Return ONLY valid JSON.

{text_truncated}

Return this JSON structure:
{{
  "course_code": "{course_code or 'extracted from text'}",
  "course_title": "...",
  "instructor": "...",
  "term": "Fall 2025 etc",
  "description": "1-2 sentence course description",
  "learning_objectives": ["objective1", "objective2"],
  "weekly_topics": [{{"week": 1, "topic": "Introduction to...", "readings": "Ch 1-2"}}],
  "assignments": [{{"name": "Midterm", "type": "exam", "weight": 25.0, "due_date": "Week 8"}}],
  "grading_breakdown": {{"Midterm": 25.0, "Final": 35.0, "Homework": 20.0, "Participation": 20.0}},
  "textbooks": ["Author - Title (Year)"],
  "prerequisites": ["CSCI-UA 101"],
  "office_hours": "Tue/Thu 2-3pm, Room 402",
  "topics_covered": ["data structures", "algorithms", "complexity analysis"]
}}

The topics_covered field should be a flat list of all distinct topics/concepts taught in the course.
If information is not found, use null or empty arrays. Never make up data."""

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                API_URL,
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": MODEL,
                    "max_tokens": 4096,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            resp.raise_for_status()
            data = resp.json()

        text_resp = data["content"][0]["text"].strip()
        if text_resp.startswith("```"):
            text_resp = text_resp.split("```")[1]
            if text_resp.startswith("json"):
                text_resp = text_resp[4:]

        raw = json.loads(text_resp)
        return ParsedSyllabus(**raw)

    except Exception as e:
        logger.error(f"Claude syllabus parsing failed: {e}")
        return _basic_extraction(text_truncated, course_code)


def _basic_extraction(text: str, course_code: str) -> ParsedSyllabus:
    """Fallback: regex-based extraction when Claude is unavailable."""
    # Try to find course title
    title_match = re.search(r'(?:course|class)\s*(?:title|name)\s*[:：]\s*(.+)', text, re.I)
    title = title_match.group(1).strip() if title_match else ""

    # Find instructor
    instructor_match = re.search(r'(?:instructor|professor|teacher)\s*[:：]\s*(.+)', text, re.I)
    instructor = instructor_match.group(1).strip() if instructor_match else None

    # Find prerequisite course codes
    prereqs = re.findall(r'[A-Z]{2,6}-[A-Z]{2,4}\s*\d{3,4}', text)

    return ParsedSyllabus(
        course_code=course_code,
        course_title=title,
        instructor=instructor,
        prerequisites=list(set(prereqs)),
    )


def write_syllabus_to_neo4j(syllabus: ParsedSyllabus, pdf_path: str) -> None:
    """Write parsed syllabus data to Neo4j, enriching the Course node and building topic DAG."""
    driver = get_neo4j()

    with driver.session() as session:
        # Update course node with syllabus data
        session.run(
            """
            MERGE (c:Course {code: $code})
            SET c.title = COALESCE($title, c.title),
                c.instructor = $instructor,
                c.term = $term,
                c.syllabus_description = $description,
                c.office_hours = $office_hours,
                c.syllabus_pdf = $pdf_path,
                c.syllabus_parsed = true
            """,
            code=syllabus.course_code,
            title=syllabus.course_title or None,
            instructor=syllabus.instructor,
            term=syllabus.term,
            description=syllabus.description,
            office_hours=syllabus.office_hours,
            pdf_path=pdf_path,
        )

        # Create Topic nodes and COVERS relationships
        for topic in syllabus.topics_covered:
            topic_clean = topic.strip().lower()
            if not topic_clean:
                continue
            session.run(
                """
                MERGE (t:Topic {name: $topic})
                WITH t
                MATCH (c:Course {code: $code})
                MERGE (c)-[:COVERS]->(t)
                """,
                topic=topic_clean, code=syllabus.course_code,
            )

        # Create weekly schedule nodes
        for wt in syllabus.weekly_topics:
            session.run(
                """
                MATCH (c:Course {code: $code})
                CREATE (w:WeeklyTopic {week: $week, topic: $topic, readings: $readings})
                CREATE (c)-[:HAS_WEEK]->(w)
                """,
                code=syllabus.course_code, week=wt.week,
                topic=wt.topic, readings=wt.readings,
            )

        # Create assignment nodes
        for a in syllabus.assignments:
            session.run(
                """
                MATCH (c:Course {code: $code})
                CREATE (a:CourseAssignment {name: $name, type: $type, weight: $weight, due_date: $due})
                CREATE (c)-[:HAS_ASSIGNMENT]->(a)
                """,
                code=syllabus.course_code, name=a.name,
                type=a.type, weight=a.weight, due_date=a.due_date,
            )

        # Grading breakdown as properties on course
        if syllabus.grading_breakdown:
            session.run(
                """
                MATCH (c:Course {code: $code})
                SET c.grading = $grading
                """,
                code=syllabus.course_code,
                grading=json.dumps(syllabus.grading_breakdown),
            )

        # Textbooks
        for book in syllabus.textbooks:
            session.run(
                """
                MERGE (b:Textbook {title: $title})
                WITH b
                MATCH (c:Course {code: $code})
                MERGE (c)-[:USES_TEXTBOOK]->(b)
                """,
                title=book, code=syllabus.course_code,
            )

        # Prerequisites as REQUIRES relationships
        for prereq in syllabus.prerequisites:
            prereq = prereq.strip()
            if prereq:
                session.run(
                    """
                    MATCH (c:Course {code: $code})
                    MERGE (p:Course {code: $prereq})
                    MERGE (c)-[:REQUIRES]->(p)
                    """,
                    code=syllabus.course_code, prereq=prereq,
                )

    logger.info(f"Wrote syllabus to Neo4j: {syllabus.course_code} — "
                f"{len(syllabus.topics_covered)} topics, {len(syllabus.assignments)} assignments, "
                f"{len(syllabus.weekly_topics)} weeks")
