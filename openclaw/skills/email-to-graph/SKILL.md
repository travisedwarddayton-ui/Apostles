---
name: email-to-graph
description: Extract academic entities from student emails and write them to Neo4j knowledge graph
triggers:
  - sync emails to graph
  - extract emails
  - process student emails
---

# Email to Graph Skill

You extract academic information from a student's emails and write structured data to Neo4j.

## What to Extract

From each email, look for:

### Course References
- Course codes like MATH-201, BIO 110, CS101, ECON-301
- Professor names associated with courses
- Pattern: 2-5 uppercase letters + 3-4 digit number

### Assignment Notifications
- Subject lines containing: assignment, homework, hw, project, lab, quiz, due, submit, submission, graded
- Extract: title, due date, course code, points/weight if mentioned
- LMS sources: Canvas (instructure.com), Blackboard, Schoology

### Exam Notifications
- Subject lines containing: exam, midterm, final, test, assessment
- Extract: title, date/time, course code, topics covered

### Grade Notifications
- Subject lines containing: grade, score, graded, points, feedback
- Extract: course code, assignment name, score

## Neo4j Write Rules

Connect to Neo4j at `bolt://neo4j:7687` (user: neo4j, password: dio_dev_2026).

### Create/Update Nodes

```cypher
// Course (merge to avoid duplicates)
MERGE (c:Course {code: $code, student_id: $student_id})
ON CREATE SET c.name = $name, c.instructor = $instructor

// Assignment
MERGE (a:Assignment {title: $title, student_id: $student_id})
ON CREATE SET a.due_date = $due_date, a.points = $points, a.source = 'email'

// Exam
MERGE (e:Exam {title: $title, student_id: $student_id})
ON CREATE SET e.date = $date, e.topics = $topics, e.source = 'email'

// Email Thread (for provenance)
MERGE (et:EmailThread {subject: $subject, date: $date, student_id: $student_id})
ON CREATE SET et.from_addr = $from, et.parsed_type = $type
```

### Create Edges

```cypher
// Link course to student
MATCH (s:Student {id: $student_id}), (c:Course {code: $code, student_id: $student_id})
MERGE (s)-[:ENROLLED_IN]->(c)

// Link assignment to course
MATCH (c:Course {code: $code, student_id: $sid}), (a:Assignment {title: $title, student_id: $sid})
MERGE (c)-[:HAS_ASSIGNMENT]->(a)

// Link exam to course
MATCH (c:Course {code: $code, student_id: $sid}), (e:Exam {title: $title, student_id: $sid})
MERGE (c)-[:HAS_EXAM]->(e)

// Link email to course
MATCH (et:EmailThread {subject: $subj, student_id: $sid}), (c:Course {code: $code, student_id: $sid})
MERGE (et)-[:ABOUT]->(c)

// Assignment due before exam (temporal ordering)
MATCH (c:Course {student_id: $sid})-[:HAS_ASSIGNMENT]->(a), (c)-[:HAS_EXAM]->(e)
WHERE a.due_date < e.date
MERGE (a)-[:DUE_BEFORE]->(e)
```

## Important Rules

- Always use MERGE, never CREATE — avoid duplicates
- Always include `student_id` on every node for tenant isolation
- Skip emails that don't contain academic content (social, spam, newsletters)
- Parse dates into ISO 8601 format (YYYY-MM-DD)
- If a course code appears but the Course node doesn't exist, create it
