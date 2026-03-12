# Module: student-profile

## Purpose
Manages core student identity and profile data. This is the central record for every student on the platform — the hub that other modules reference.

## Responsibilities
- Student registration and authentication
- Profile CRUD (name, email, year, major, institution)
- Student-to-LMS account mapping (Canvas user ID, etc.)
- Institution management (which school, which LMS instance)
- FERPA compliance — data access controls and audit logging

## Data Model
```sql
students:
  id              UUID PRIMARY KEY
  email           VARCHAR UNIQUE NOT NULL
  first_name      VARCHAR NOT NULL
  last_name       VARCHAR NOT NULL
  institution_id  UUID REFERENCES institutions(id)
  academic_year   VARCHAR  -- Freshman, Sophomore, Junior, Senior
  major           VARCHAR
  created_at      TIMESTAMP
  updated_at      TIMESTAMP

institutions:
  id              UUID PRIMARY KEY
  name            VARCHAR NOT NULL
  lms_type        VARCHAR  -- canvas, schoology, blackboard
  lms_base_url    VARCHAR
  sis_type        VARCHAR
  created_at      TIMESTAMP

lms_accounts:
  id              UUID PRIMARY KEY
  student_id      UUID REFERENCES students(id)
  lms_type        VARCHAR NOT NULL
  lms_user_id     VARCHAR NOT NULL
  access_token    VARCHAR  -- encrypted
  token_expires   TIMESTAMP
  created_at      TIMESTAMP
```

## Contract
See `contracts/student-profile.yaml` for the API this module exposes.

### Endpoints
- `POST /students` — register new student
- `GET /students/{id}` — get profile
- `PUT /students/{id}` — update profile
- `GET /students/{id}/lms-accounts` — list linked LMS accounts
- `POST /students/{id}/lms-accounts` — link LMS account

## Dependencies
- PostgreSQL (owns `students`, `institutions`, `lms_accounts` tables)
- No dependency on other modules — other modules depend on THIS

## Security
- Encrypt LMS access tokens at rest (Fernet or AWS KMS)
- Audit log every data access (FERPA requirement)
- Rate limit profile endpoints
- JWT auth for all endpoints

## Testing
- Unit tests for CRUD operations
- Test FERPA audit logging
- Test token encryption/decryption
- Test institution onboarding flow

## Current Status
Not started — scaffolding only.
