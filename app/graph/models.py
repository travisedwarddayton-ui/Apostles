"""Neo4j node and edge type definitions for the student academic DAG."""

# Node labels
STUDENT = "Student"
UNIVERSITY = "University"
COURSE = "Course"
ASSIGNMENT = "Assignment"
EXAM = "Exam"
CLASS_SESSION = "ClassSession"
CALENDAR_EVENT = "CalendarEvent"
EMAIL_THREAD = "EmailThread"

# Relationship types
ENROLLED_IN = "ENROLLED_IN"
ATTENDS = "ATTENDS"
HAS_ASSIGNMENT = "HAS_ASSIGNMENT"
HAS_EXAM = "HAS_EXAM"
HAS_SESSION = "HAS_SESSION"
DUE_BEFORE = "DUE_BEFORE"
DEPENDS_ON = "DEPENDS_ON"
COVERS = "COVERS"
HAS_EVENT = "HAS_EVENT"
ABOUT = "ABOUT"
MENTIONS = "MENTIONS"
