# Dio Platform — Architecture Blueprint

## System Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                        CLIENT LAYER                              │
│                                                                  │
│   ┌─────────────┐  ┌─────────────┐  ┌─────────────────────┐     │
│   │  iOS App    │  │ Android App │  │  Web App (PWA)      │     │
│   │  (Expo)     │  │  (Expo)     │  │  (Expo Web)         │     │
│   └──────┬──────┘  └──────┬──────┘  └──────────┬──────────┘     │
│          └────────────────┼─────────────────────┘               │
│                           │ HTTPS / JWT                          │
└───────────────────────────┼──────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│                     API GATEWAY                                  │
│                           │                                      │
│   ┌───────────────────────▼───────────────────────────────┐      │
│   │              FastAPI Application                      │      │
│   │  ┌──────────┐ ┌───────────┐ ┌────────────────────┐   │      │
│   │  │   Auth   │ │   CORS    │ │   Rate Limiting    │   │      │
│   │  │  (JWT)   │ │           │ │   (Redis-backed)   │   │      │
│   │  └──────────┘ └───────────┘ └────────────────────┘   │      │
│   └───────────────────────┬───────────────────────────────┘      │
│                           │                                      │
└───────────────────────────┼──────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│                    SERVICE LAYER                                 │
│                           │                                      │
│   ┌───────────┐  ┌───────▼──────┐  ┌──────────────────┐         │
│   │  canvas   │  │  student     │  │   study          │         │
│   │  sync     │  │  profile     │  │   engine         │         │
│   │           │  │              │  │                   │         │
│   │ Canvas API│  │ CRUD + Auth  │  │ Workload Scoring │         │
│   │ OAuth2    │  │ FERPA Audit  │  │ Nudge Generation │         │
│   │ Data Norm │  │ LMS Mapping  │  │ Study Plans      │         │
│   └─────┬─────┘  └──────┬───────┘  └────────┬─────────┘         │
│         │               │                    │                   │
│   ┌─────┴─────┐  ┌──────┴───────┐  ┌────────┴─────────┐         │
│   │  campus   │  │ notifications│  │ (future modules) │         │
│   │  life     │  │              │  │                   │         │
│   │           │  │ Push (Expo)  │  │ analytics         │         │
│   │ Dining    │  │ Email (SES)  │  │ data-export       │         │
│   │ Events    │  │ Preferences  │  │                   │         │
│   │ Buildings │  │ Quiet Hours  │  │                   │         │
│   └─────┬─────┘  └──────┬───────┘  └──────────────────┘         │
│         │               │                                        │
└─────────┼───────────────┼────────────────────────────────────────┘
          │               │
┌─────────┼───────────────┼────────────────────────────────────────┐
│         │          DATA LAYER                                    │
│         │               │                                        │
│   ┌─────▼───────────────▼──────────────────┐  ┌──────────────┐   │
│   │         PostgreSQL 16                  │  │   Redis 7    │   │
│   │                                        │  │              │   │
│   │  students    courses     assignments   │  │  Sessions    │   │
│   │  institutions grades     exams         │  │  Rate limits │   │
│   │  lms_accounts sync_status nudges       │  │  Cache       │   │
│   │  notifications audit_log  preferences  │  │              │   │
│   └────────────────────────────────────────┘  └──────────────┘   │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│                  EXTERNAL SERVICES                               │
│                           │                                      │
│   ┌───────────┐  ┌───────┴──────┐  ┌──────────────────┐         │
│   │ Canvas    │  │  Expo Push   │  │  AWS SES         │         │
│   │ LMS API   │  │  Service     │  │  (email)         │         │
│   └───────────┘  └──────────────┘  └──────────────────┘         │
│                                                                  │
│   ┌───────────┐  ┌──────────────┐                                │
│   │ Schoology │  │  Dining      │  (Phase 2+ integrations)      │
│   │ API       │  │  APIs        │                                │
│   └───────────┘  └──────────────┘                                │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
```

## Data Flow: Student Opens App

```
1. Student opens Dio → React Native loads cached data immediately (optimistic)
2. App sends GET /api/v1/study/students/{id}/study-plan
   → JWT validated by api-gateway
   → Routed to study-engine
   → study-engine queries PostgreSQL for courses, assignments, exams
   → Calculates workload scores + recommended study hours
   → Returns study plan JSON
3. App renders dashboard with schedule, assignments, nudges
4. Background: canvas-sync runs periodic job (every 15 min)
   → Pulls latest from Canvas API
   → Normalizes + upserts into PostgreSQL
   → If new exam detected → study-engine recalculates → notifications sends nudge
```

## Data Flow: Canvas Sync

```
1. Cron triggers canvas-sync every 15 minutes
2. For each active student:
   a. Refresh OAuth2 token if needed
   b. GET /api/v1/courses → normalize → upsert courses table
   c. GET /api/v1/courses/{id}/assignments → normalize → upsert assignments table
   d. GET /api/v1/calendar_events → check for exams → upsert exams table
   e. GET /api/v1/courses/{id}/grades → upsert grades table
3. Compare with previous sync → detect changes
4. If material change (new assignment, grade posted, exam added):
   → Emit event to study-engine for recalculation
   → study-engine generates/updates nudges
   → notifications delivers via push/email
```

## Module Communication

```
Modules communicate through PostgreSQL (shared database) in MVP.
At scale, this becomes event-driven (message queue).

MVP (monolith):
  canvas-sync ──writes──▶ PostgreSQL ◀──reads── study-engine
  student-profile ──writes──▶ PostgreSQL ◀──reads── canvas-sync
  study-engine ──calls──▶ notifications (direct function call)

Scale (microservices):
  canvas-sync ──publishes──▶ Event Bus ◀──subscribes── study-engine
  study-engine ──publishes──▶ Event Bus ◀──subscribes── notifications
```

## Authentication Architecture

```
┌──────────┐     ┌──────────────┐     ┌──────────────┐
│  Student  │────▶│  Register    │────▶│  PostgreSQL  │
│           │     │  /auth/signup│     │  users table │
└──────────┘     └──────────────┘     └──────────────┘
      │
      │          ┌──────────────┐     ┌──────────────┐
      └─────────▶│  Login       │────▶│  JWT Issued  │
                 │  /auth/login │     │  (15m access  │
                 └──────────────┘     │   7d refresh) │
                                      └──────┬───────┘
                                             │
                 ┌──────────────┐             │
                 │  Every API   │◀────────────┘
                 │  Request     │  Authorization: Bearer {token}
                 │  → Validate  │
                 │  → Route     │
                 └──────────────┘
```

## Technology Justifications

### Frontend: React Native (Expo)
- **Why not Flutter:** Smaller talent pool, Dart is niche, harder to find contributors
- **Why not pure Web:** Students live on phones — native push notifications and offline support are critical
- **Why Expo:** Managed workflow eliminates native build complexity, supports iOS + Android + Web from one codebase, free push notification service

### Backend: FastAPI (Python 3.12)
- **Why not Django:** FastAPI is faster (async), lighter, better for API-first design. Django's ORM and template system are unnecessary overhead.
- **Why not Node/Express:** Python has superior ML/data science ecosystem (scikit-learn, pandas). Study-engine is the differentiator — language should serve it.
- **Why Python 3.12:** Latest stable, performance improvements, better type hints

### Database: PostgreSQL 16
- **Why not MongoDB:** Student data is highly relational (students → courses → assignments → grades). Joins are fundamental. Schema enforcement prevents data corruption.
- **Why not MySQL:** PostgreSQL has better JSON support (for flexible institution configs), better full-text search, and richer extension ecosystem.
- **Why Redis alongside:** Session caching, rate limiting, and real-time pub/sub for notifications need sub-millisecond reads. PostgreSQL handles persistent data; Redis handles ephemeral/hot data.

### AI/ML: scikit-learn + Claude API
- **Why not PyTorch/TensorFlow:** Overkill for workload scoring and study recommendations. The v1 model is rule-based with lightweight gradient boosting — doesn't need GPU or deep learning.
- **Why scikit-learn:** Battle-tested, runs on CPU, ships in any Python environment. XGBoost/LightGBM for v2 when we have enough training data.
- **Why Claude API (future):** If we add a conversational "Ask Dio" feature, Claude provides the best reasoning for academic context. Direct API call — no framework needed.
