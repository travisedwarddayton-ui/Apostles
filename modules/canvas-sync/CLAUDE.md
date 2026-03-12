# Module: canvas-sync

## Purpose
Integrates with the Canvas LMS REST API to pull academic data into Dio. This is the primary data pipeline for MVP — courses, assignments, exams, grades, and calendar events.

## Responsibilities
- OAuth2 authentication flow with Canvas instances
- Periodic sync of student academic data (courses, assignments, grades)
- Webhook listener for real-time Canvas updates (if available)
- Data normalization into Dio's internal schema
- Error handling for API rate limits, token expiration, downtime

## Key APIs
- Canvas REST API v1: https://canvas.instructure.com/doc/api/
- Priority endpoints: `/api/v1/courses`, `/api/v1/courses/:id/assignments`, `/api/v1/users/:id/enrollments`, `/api/v1/calendar_events`
- Auth: OAuth2 (institutional) or API access tokens (developer)

## Data Flow
```
Canvas Instance → OAuth2 → canvas-sync service → normalize → PostgreSQL
                                                            ↓
                                                   student-profile (reads)
                                                   study-engine (reads)
```

## Contract
See `contracts/canvas-sync.yaml` for the internal API this module exposes.

### Input
- Canvas API credentials (per-institution OAuth2 config)
- Student Canvas user ID mapping

### Output
- Normalized course records → `courses` table
- Normalized assignments → `assignments` table
- Normalized grades → `grades` table
- Sync status/health → `sync_status` table

## Dependencies
- PostgreSQL (shared database)
- `student-profile` module (reads student-to-canvas mapping)
- No direct dependency on other modules

## Tech Notes
- Canvas API rate limit: 700 requests/10 seconds per token
- Use exponential backoff on 403/429 responses
- Institutional API access requires admin approval — design for mock data fallback
- Different Canvas instances may have different API versions — handle gracefully

## Testing
- Unit tests mock Canvas API responses (use `responses` or `httpx` mock)
- Integration test against Canvas Free-for-Teacher sandbox
- Test rate limit handling, token refresh, and partial sync recovery

## Current Status
Not started — scaffolding only.
