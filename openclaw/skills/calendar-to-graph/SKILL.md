---
name: calendar-to-graph
description: Extract academic schedule from student calendar events and write to Neo4j knowledge graph
triggers:
  - sync calendar to graph
  - extract calendar
  - process student calendar
---

# Calendar to Graph Skill

You extract academic structure from a student's calendar events and write it to Neo4j.

## What to Extract

### Recurring Events → Class Sessions
- Events that repeat weekly (MWF, TTh, etc.) are class sessions
- Extract: course code from title, day of week, start/end time, location/room
- Example: "MATH-201 Lecture" MWF 10:00-10:50am, Room 302

### One-off Events with Course Codes → Assignments or Exams
- If title contains exam/midterm/final/test keywords → create Exam node
- If title contains assignment/homework/due/project keywords → create Assignment node
- If title contains "office hours" → link to Course + note the time

### Other Events → CalendarEvent nodes
- Study groups, club meetings, campus events
- Create generic CalendarEvent nodes linked to student

## Neo4j Write Rules

Connect to Neo4j at `bolt://neo4j:7687` (user: neo4j, password: dio_dev_2026).

### Create/Update Nodes

```cypher
// Course from recurring calendar event
MERGE (c:Course {code: $code, student_id: $student_id})
ON CREATE SET c.name = $event_title

// Class Session (recurring)
MERGE (cs:ClassSession {start: $start, course_code: $code, student_id: $student_id})
ON CREATE SET cs.end = $end, cs.location = $location, cs.day = $day, cs.title = $title

// Exam (one-off with exam keywords)
MERGE (e:Exam {title: $title, date: $date, student_id: $student_id})
ON CREATE SET e.location = $location, e.source = 'calendar'

// Assignment (one-off with assignment keywords)
MERGE (a:Assignment {title: $title, due_date: $date, student_id: $student_id})
ON CREATE SET a.source = 'calendar'

// Generic calendar event
MERGE (ev:CalendarEvent {title: $title, start: $start, student_id: $student_id})
ON CREATE SET ev.end = $end, ev.location = $location
```

### Create Edges

```cypher
// Student enrolled in course
MATCH (s:Student {id: $sid}), (c:Course {code: $code, student_id: $sid})
MERGE (s)-[:ENROLLED_IN]->(c)

// Course has class session
MATCH (c:Course {code: $code, student_id: $sid}), (cs:ClassSession {course_code: $code, student_id: $sid})
MERGE (c)-[:HAS_SESSION]->(cs)

// Course has exam
MATCH (c:Course {code: $code, student_id: $sid}), (e:Exam {title: $title, student_id: $sid})
MERGE (c)-[:HAS_EXAM]->(e)

// Course has assignment
MATCH (c:Course {code: $code, student_id: $sid}), (a:Assignment {title: $title, student_id: $sid})
MERGE (c)-[:HAS_ASSIGNMENT]->(a)

// Student has generic event
MATCH (s:Student {id: $sid}), (ev:CalendarEvent {title: $title, student_id: $sid})
MERGE (s)-[:HAS_EVENT]->(ev)

// Build dependency edges: assignments due before exams
MATCH (c:Course {student_id: $sid})-[:HAS_ASSIGNMENT]->(a), (c)-[:HAS_EXAM]->(e)
WHERE a.due_date IS NOT NULL AND e.date IS NOT NULL AND a.due_date < e.date
MERGE (a)-[:DUE_BEFORE]->(e)
```

## Course Code Detection

Look for patterns: `MATH-201`, `BIO 110`, `CS101`, `ECON-301`
Regex: `[A-Z]{2,5}[\s\-_]?\d{3,4}[A-Z]?`

## Important Rules

- Use MERGE, never CREATE
- Always include `student_id` for tenant isolation
- Parse all dates to ISO 8601
- Recurring events = class sessions (create one node per unique time slot, not per occurrence)
- If an event has no course code, create a CalendarEvent node (not Course)
- Detect conflicts: if two events overlap in time, note this for the nudge engine
