# Module: notifications

## Purpose
Delivers study nudges, reminders, and alerts to students via push notifications and email. Acts as the delivery pipeline — does NOT decide what to send (that's study-engine's job).

## Responsibilities
- Push notification delivery (iOS + Android via Expo Push / Firebase)
- Email notification delivery (transactional email via SendGrid or SES)
- Notification preferences per student (opt-in/out, quiet hours)
- Delivery tracking (sent, opened, dismissed)
- Rate limiting (don't spam students)

## Contract
See `contracts/notifications.yaml` for the API.

### Endpoints
- `POST /notifications/send` — send a notification (called by study-engine)
- `GET /students/{id}/notifications` — notification history
- `PUT /students/{id}/notification-preferences` — update preferences
- `POST /notifications/{id}/track` — track open/dismiss events

### Input Schema (from study-engine)
```json
{
  "student_id": "uuid",
  "type": "push | email | both",
  "title": "Math Exam in 3 Days",
  "body": "Recommended: study 1.5 hours today. Focus on Chapter 7.",
  "priority": "high | normal | low",
  "scheduled_at": "2026-04-10T09:00:00Z"
}
```

## Dependencies
- PostgreSQL (notification log, preferences)
- `student-profile` (reads student contact info, device tokens)
- External: Expo Push API, SendGrid/SES

## Quiet Hours
- Default: 10pm–7am local time (student timezone)
- Student-configurable
- High priority (exam tomorrow) can override quiet hours

## Testing
- Unit test notification formatting
- Test quiet hours enforcement
- Test rate limiting (max 5 notifications/day default)
- Mock external delivery APIs

## Current Status
Not started — scaffolding only.
