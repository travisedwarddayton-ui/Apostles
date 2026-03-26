"""Entity extraction using spaCy NER.

Extracts people, organizations, dates, money, events, and academic
entities from email text. Runs locally, no API calls.
"""

import re
import logging
from functools import lru_cache
from dataclasses import dataclass, field

import spacy

logger = logging.getLogger(__name__)

COURSE_PATTERN = re.compile(r"\b([A-Z]{2,5})[\s\-_]?(\d{3,4}[A-Z]?)\b")
MONEY_PATTERN = re.compile(r"\$[\d,]+\.?\d*")


@dataclass
class ExtractedEntity:
    name: str
    type: str  # Person, Organization, Date, Money, Course, Topic, Location
    properties: dict = field(default_factory=dict)


@dataclass
class ExtractionResult:
    entities: list[ExtractedEntity]
    category: str  # academic, finance, career, social, marketing, transactional


@lru_cache(maxsize=1)
def get_nlp():
    """Load spaCy model (cached)."""
    logger.info("Loading spaCy model: en_core_web_sm")
    return spacy.load("en_core_web_sm")


# spaCy entity label → our entity type
LABEL_MAP = {
    "PERSON": "Person",
    "ORG": "Organization",
    "GPE": "Location",
    "LOC": "Location",
    "DATE": "Date",
    "TIME": "Date",
    "MONEY": "Money",
    "PRODUCT": "Product",
    "EVENT": "Event",
    "WORK_OF_ART": "Topic",
    "FAC": "Location",
}

# Category detection keywords
CATEGORY_SIGNALS = {
    "academic": [
        "assignment", "homework", "exam", "midterm", "final", "grade", "course",
        "lecture", "professor", "syllabus", "canvas", "blackboard", "schoology",
        "enrollment", "semester", "class", "gpa", "dean", "registrar",
    ],
    "finance": [
        "payment", "invoice", "transfer", "balance", "account", "bank", "credit",
        "debit", "transaction", "statement", "bill", "refund", "subscription",
        "charge", "receipt", "wire", "deposit",
    ],
    "career": [
        "job", "application", "interview", "resume", "linkedin", "recruiter",
        "position", "hiring", "salary", "offer", "internship", "career",
    ],
    "social": [
        "invitation", "event", "party", "meetup", "dinner", "birthday",
        "celebration", "gathering",
    ],
    "marketing": [
        "unsubscribe", "newsletter", "promotion", "discount", "sale", "offer",
        "deal", "limited time", "subscribe", "free trial",
    ],
    "transactional": [
        "confirmation", "receipt", "order", "shipping", "delivery", "tracking",
        "verification", "password reset", "security alert", "two-factor",
    ],
}


def extract_entities(subject: str, from_addr: str | None, snippet: str | None) -> ExtractionResult:
    """Extract entities and categorize an email using spaCy NER."""
    nlp = get_nlp()

    # Combine text for NER
    text_parts = []
    if subject:
        text_parts.append(subject)
    if snippet:
        text_parts.append(snippet[:500])
    text = ". ".join(text_parts)

    entities = []
    seen_names = set()

    # spaCy NER
    doc = nlp(text)
    for ent in doc.ents:
        entity_type = LABEL_MAP.get(ent.label_)
        if not entity_type:
            continue
        name = ent.text.strip()
        if not name or len(name) < 2 or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        entities.append(ExtractedEntity(name=name, type=entity_type))

    # Course code extraction (spaCy won't catch these)
    for match in COURSE_PATTERN.finditer(text):
        code = f"{match.group(1)}-{match.group(2)}"
        if code.lower() not in seen_names:
            seen_names.add(code.lower())
            entities.append(ExtractedEntity(name=code, type="Course"))

    # Money extraction (supplement spaCy)
    for match in MONEY_PATTERN.finditer(text):
        amount = match.group()
        if amount not in seen_names:
            seen_names.add(amount)
            entities.append(ExtractedEntity(
                name=amount, type="Money", properties={"amount": amount}
            ))

    # Extract organization from sender domain
    if from_addr and "@" in from_addr:
        domain = from_addr.split("@")[-1]
        # Skip generic domains
        if domain not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com"):
            org_name = domain.split(".")[0].title()
            if org_name.lower() not in seen_names:
                seen_names.add(org_name.lower())
                entities.append(ExtractedEntity(
                    name=org_name, type="Organization",
                    properties={"domain": domain},
                ))

    # Categorize
    category = _categorize(subject, snippet)

    return ExtractionResult(entities=entities, category=category)


def _categorize(subject: str | None, snippet: str | None) -> str:
    """Determine email category from keywords."""
    text = f"{subject or ''} {snippet or ''}".lower()

    scores = {}
    for category, keywords in CATEGORY_SIGNALS.items():
        scores[category] = sum(1 for kw in keywords if kw in text)

    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "general"
