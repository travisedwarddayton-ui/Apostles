---
name: student-onboard
description: Onboard a new student — connect their email account and start initial sync
triggers:
  - onboard student
  - connect student email
  - add new student
---

# Student Onboard Skill

When asked to onboard a student, you will:

1. **Connect their email account** using IMAP credentials provided:
   - Email address (their .edu address)
   - App password or OAuth token
   - IMAP server (auto-detect from domain: imap.gmail.com for Google, outlook.office365.com for Microsoft)

2. **Store the connection** in the student's profile so future syncs can pull new data.

3. **Run an initial sync** by invoking the `email-to-graph` and `calendar-to-graph` skills for this student.

## Input Format

You will receive a JSON object:
```json
{
  "student_id": "uuid",
  "email": "jsmith@heritage.edu",
  "provider": "microsoft" or "google",
  "access_token": "oauth-token-here"
}
```

## Output

Return a JSON summary:
```json
{
  "status": "onboarded",
  "student_id": "uuid",
  "emails_synced": 150,
  "calendar_events_synced": 45,
  "courses_detected": ["MATH-201", "BIO-110", "CS-101"]
}
```
