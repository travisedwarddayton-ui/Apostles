"""NYU Course Catalog Scraper — pulls ALL courses from bulletins.nyu.edu.

The NYU Bulletin is the public course catalog — no auth needed.
~2000 departments, thousands of courses with descriptions + prerequisites.

Run: python -m app.syllabus.nyu_catalog
"""

import asyncio
import json
import logging
import re
from pathlib import Path

from playwright.async_api import async_playwright

from app.neo4j_driver import get_neo4j

logger = logging.getLogger(__name__)

BULLETIN_URL = "https://bulletins.nyu.edu/courses/"
DATA_DIR = Path("/tmp/dio-nyu-syllabi")
DATA_DIR.mkdir(exist_ok=True)


async def scrape_nyu_catalog() -> dict:
    """Scrape the entire NYU course catalog from the public bulletin."""
    logger.info("Starting NYU Bulletin catalog scrape")
    all_courses = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        # Get all department URLs
        await page.goto(BULLETIN_URL, timeout=30000)
        dept_links = await page.evaluate("""
            () => Array.from(document.querySelectorAll('a'))
                .filter(a => a.href.includes('/courses/') &&
                             a.href !== 'https://bulletins.nyu.edu/courses/' &&
                             !a.href.endsWith('#') &&
                             !a.href.includes('#'))
                .map(a => ({name: a.textContent.trim(), href: a.href}))
                .filter(a => a.name.length > 2 && a.name.length < 100)
        """)

        logger.info(f"Found {len(dept_links)} departments")

        # Scrape each department
        for i, dept in enumerate(dept_links):
            try:
                courses = await _scrape_department(page, dept)
                all_courses.extend(courses)

                if (i + 1) % 50 == 0:
                    logger.info(f"  Progress: {i+1}/{len(dept_links)} departments, {len(all_courses)} courses")

            except Exception as e:
                logger.debug(f"  Dept '{dept['name']}' failed: {e}")

            await asyncio.sleep(0.2)  # Rate limit

        await browser.close()

    # Save raw data
    raw_path = DATA_DIR / "nyu_catalog_raw.json"
    raw_path.write_text(json.dumps(all_courses, indent=2, default=str))
    logger.info(f"Saved {len(all_courses)} courses to {raw_path}")

    # Write to Neo4j
    written = _write_courses_to_neo4j(all_courses)

    return {
        "departments": len(dept_links),
        "courses": len(all_courses),
        "written_to_neo4j": written,
    }


async def _scrape_department(page, dept: dict) -> list[dict]:
    """Scrape all courses from one department page."""
    await page.goto(dept["href"], timeout=15000)

    # Extract the department code from the page title/URL
    dept_code_match = re.search(r'/courses/([^/]+)/', dept["href"])
    dept_code = dept_code_match.group(1).upper().replace("_", "-") if dept_code_match else ""

    courses = await page.evaluate("""
        () => {
            const blocks = document.querySelectorAll('.courseblock');
            return Array.from(blocks).map(b => {
                const titleEl = b.querySelector('.courseblocktitle strong, .courseblocktitle');
                const descEl = b.querySelector('.courseblockdesc, .cb_desc');
                const extraEls = b.querySelectorAll('.courseblockextra, .cb_extra');

                let prereqs = '';
                let credits = '';
                for (const el of extraEls) {
                    const text = el.textContent || '';
                    if (text.toLowerCase().includes('prerequisite')) prereqs = text.trim();
                    if (text.toLowerCase().includes('credit') || text.toLowerCase().includes('unit')) credits = text.trim();
                }

                const titleText = (titleEl || {}).textContent?.trim() || '';
                // Parse "CSCI-UA 101 Introduction to Computer Science" format
                const match = titleText.match(/^([A-Z]{2,6}[\\-\\s][A-Z]{2,4}\\s*\\d{3,4}[A-Z]?)\\s+(.+?)\\s*(\\d+(?:\\.\\d+)?\\s*(?:credits?|units?|Hours?))?$/i);

                return {
                    raw_title: titleText,
                    code: match ? match[1].trim() : '',
                    title: match ? match[2].trim() : titleText,
                    credits: match && match[3] ? match[3].trim() : credits,
                    description: (descEl || {}).textContent?.trim() || '',
                    prerequisites_raw: prereqs,
                };
            }).filter(c => c.raw_title);
        }
    """)

    # Add department info
    for c in courses:
        c["department"] = dept["name"]
        c["department_code"] = dept_code
        if not c["code"]:
            # Try to extract code from raw_title
            code_match = re.match(r'([A-Z]{2,6}[\-\s][A-Z]{2,4}\s*\d{3,4}[A-Z]?)', c["raw_title"])
            if code_match:
                c["code"] = code_match.group(1).strip()

    return [c for c in courses if c.get("code")]


def _write_courses_to_neo4j(courses: list[dict]) -> int:
    """Write course nodes to Neo4j. Returns count written."""
    driver = get_neo4j()
    written = 0

    with driver.session() as session:
        session.run(
            "MERGE (u:University {domain: 'nyu.edu'}) ON CREATE SET u.name = 'New York University'"
        )

        for c in courses:
            code = c.get("code", "").strip()
            title = c.get("title", "").strip()
            if not code:
                continue

            session.run(
                """
                MERGE (c:Course {code: $code})
                SET c.title = $title,
                    c.department = $dept,
                    c.department_code = $dept_code,
                    c.description = $description,
                    c.credits = $credits,
                    c.prerequisites_raw = $prereqs_raw,
                    c.university = 'nyu.edu'
                WITH c
                MATCH (u:University {domain: 'nyu.edu'})
                MERGE (c)-[:OFFERED_BY]->(u)
                """,
                code=code, title=title,
                dept=c.get("department", ""),
                dept_code=c.get("department_code", ""),
                description=c.get("description", "")[:2000],  # Cap desc length
                credits=c.get("credits", ""),
                prereqs_raw=c.get("prerequisites_raw", ""),
            )

            # Department node
            dept_code = c.get("department_code", "")
            if dept_code:
                session.run(
                    """
                    MERGE (d:Department {code: $dept_code})
                    ON CREATE SET d.name = $dept_name
                    WITH d
                    MATCH (c:Course {code: $code})
                    MERGE (c)-[:IN_DEPARTMENT]->(d)
                    """,
                    dept_code=dept_code, dept_name=c.get("department", ""), code=code,
                )

            written += 1

        # Parse prerequisite strings into REQUIRES relationships
        _parse_prerequisites(session)

    logger.info(f"Wrote {written} courses to Neo4j")
    return written


def _parse_prerequisites(session):
    """Parse prerequisite strings into REQUIRES edges."""
    result = session.run(
        """
        MATCH (c:Course)
        WHERE c.prerequisites_raw IS NOT NULL AND c.prerequisites_raw <> ''
        RETURN c.code AS code, c.prerequisites_raw AS prereqs
        """
    )

    edges = 0
    for record in result:
        code = record["code"]
        prereqs_raw = record["prereqs"]

        # Extract course codes: "CSCI-UA 101", "MATH-UA 121", "ACCT-UB 001"
        prereq_codes = re.findall(r'[A-Z]{2,6}[\-\s][A-Z]{2,4}\s*\d{3,4}', prereqs_raw)

        for prereq_code in prereq_codes:
            prereq_code = prereq_code.strip()
            if prereq_code != code:  # no self-references
                session.run(
                    """
                    MATCH (c:Course {code: $code})
                    MERGE (p:Course {code: $prereq_code})
                    MERGE (c)-[:REQUIRES]->(p)
                    """,
                    code=code, prereq_code=prereq_code,
                )
                edges += 1

    logger.info(f"Created {edges} prerequisite relationships")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(scrape_nyu_catalog())
