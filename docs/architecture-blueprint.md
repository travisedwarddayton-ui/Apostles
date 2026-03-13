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
│                  GCP CLOUD RUN                                   │
│                           │                                      │
│   ┌───────────────────────▼───────────────────────────────┐      │
│   │         Docker Container: dio-api                     │      │
│   │              FastAPI Application                      │      │
│   │  ┌──────────┐ ┌───────────┐ ┌────────────────────┐   │      │
│   │  │   Auth   │ │   CORS    │ │   Rate Limiting    │   │      │
│   │  │  (JWT)   │ │           │ │   (Redis-backed)   │   │      │
│   │  └──────────┘ └───────────┘ └────────────────────┘   │      │
│   └───────────────────────┬───────────────────────────────┘      │
│                           │                                      │
│   ┌───────────────────────▼───────────────────────────────┐      │
│   │         Docker Container: dio-worker                  │      │
│   │         Canvas Sync + Study Engine (background)       │      │
│   │  ┌──────────────┐ ┌──────────────┐ ┌──────────────┐  │      │
│   │  │  canvas-sync │ │ study-engine │ │ notifications │  │      │
│   │  │  (periodic)  │ │ (on-demand)  │ │ (triggered)   │  │      │
│   │  └──────────────┘ └──────────────┘ └──────────────┘  │      │
│   └───────────────────────────────────────────────────────┘      │
│                                                                  │
│   ┌─────────────────────────────────────────────┐                │
│   │  Artifact Registry: dio-platform images     │                │
│   └─────────────────────────────────────────────┘                │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│                    SERVICE LAYER (modules in containers)         │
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
│   │ Dining    │  │ Email        │  │ data-export       │         │
│   │ Events    │  │ (SendGrid)   │  │                   │         │
│   │ Buildings │  │ Preferences  │  │                   │         │
│   └─────┬─────┘  └──────┬───────┘  └──────────────────┘         │
│         │               │                                        │
└─────────┼───────────────┼────────────────────────────────────────┘
          │               │
┌─────────┼───────────────┼────────────────────────────────────────┐
│         │          DATA LAYER (GCP Managed)                      │
│         │               │                                        │
│   ┌─────▼───────────────▼──────────────────┐  ┌──────────────┐   │
│   │      Cloud SQL (PostgreSQL 16)         │  │ Memorystore  │   │
│   │                                        │  │  (Redis 7)   │   │
│   │  students    courses     assignments   │  │              │   │
│   │  institutions grades     exams         │  │  Sessions    │   │
│   │  lms_accounts sync_status nudges       │  │  Rate limits │   │
│   │  notifications audit_log  preferences  │  │  Cache       │   │
│   └────────────────────────────────────────┘  └──────────────┘   │
│                                                                  │
│   ┌────────────────────────────────────────┐                     │
│   │      Cloud Storage (backups, assets)   │                     │
│   └────────────────────────────────────────┘                     │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│                  EXTERNAL SERVICES                               │
│                           │                                      │
│   ┌───────────┐  ┌───────┴──────┐  ┌──────────────────┐         │
│   │ Canvas    │  │  Expo Push   │  │  SendGrid        │         │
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

## Docker Architecture

```
dio-platform/
├── Dockerfile.api          # FastAPI app (api-gateway + module routers)
├── Dockerfile.worker       # Background jobs (canvas-sync, study-engine cron)
├── docker-compose.yml      # Local dev: api + worker + postgres + redis
├── docker-compose.prod.yml # Production overrides
└── modules/
    └── (each module is a Python package imported into the containers)
```

### Container Strategy
```
MVP (2 containers):
  dio-api    → FastAPI serving all API routes (Cloud Run, scales to zero)
  dio-worker → Background sync + study engine recalculation (Cloud Run Jobs / always-on)

Scale (per-module containers):
  dio-api         → API gateway only
  dio-canvas      → Canvas sync worker
  dio-study       → Study engine service
  dio-notify      → Notification delivery
  dio-frontend    → Static build served via Cloud CDN
```

### Local Development
```bash
# Start everything locally
docker compose up

# Runs:
#   dio-api     → localhost:8000 (FastAPI + hot reload)
#   dio-worker  → background jobs
#   postgres    → localhost:5432
#   redis       → localhost:6379
```

## Data Flow: Student Opens App

```
1. Student opens Dio → React Native loads cached data immediately (optimistic)
2. App sends GET /api/v1/study/students/{id}/study-plan
   → Cloud Run receives request, auto-scales container if needed
   → JWT validated by api-gateway
   → Routed to study-engine
   → study-engine queries Cloud SQL for courses, assignments, exams
   → Calculates workload scores + recommended study hours
   → Returns study plan JSON
3. App renders dashboard with schedule, assignments, nudges
4. Background: dio-worker runs canvas-sync (Cloud Scheduler triggers every 15 min)
   → Pulls latest from Canvas API
   → Normalizes + upserts into Cloud SQL
   → If new exam detected → study-engine recalculates → notifications sends nudge
```

## Data Flow: Canvas Sync

```
1. Cloud Scheduler triggers dio-worker every 15 minutes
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
   → notifications delivers via push/email (SendGrid)
```

## Module Communication

```
Modules communicate through Cloud SQL (shared database) in MVP.
At scale, this becomes event-driven (Pub/Sub).

MVP (monolith in 2 containers):
  canvas-sync ──writes──▶ Cloud SQL ◀──reads── study-engine
  student-profile ──writes──▶ Cloud SQL ◀──reads── canvas-sync
  study-engine ──calls──▶ notifications (direct function call)

Scale (microservices):
  canvas-sync ──publishes──▶ Cloud Pub/Sub ◀──subscribes── study-engine
  study-engine ──publishes──▶ Cloud Pub/Sub ◀──subscribes── notifications
```

## Authentication Architecture

```
┌──────────┐     ┌──────────────┐     ┌──────────────┐
│  Student  │────▶│  Register    │────▶│  Cloud SQL   │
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

## CI/CD Pipeline

```
Push to main/PR → Cloud Build trigger
  1. Build Docker images (dio-api, dio-worker)
  2. Run tests inside containers
  3. Push to Artifact Registry
  4. Deploy to Cloud Run (staging)
  5. Run smoke tests
  6. Promote to production (manual gate)
```

## Technology Justifications

### Cloud: GCP + Cloud Run (Docker)
- **Why GCP over AWS:** Cloud Run's always-free tier (2M requests/month) is ideal for MVP. Scales to zero = $0 when no students are active. AWS EC2 runs 24/7 even when idle.
- **Why Cloud Run over GCE/GKE:** Fully managed, no server ops, auto-scaling built in, per-request billing. GKE is overkill until 10K+ users.
- **Why Docker:** Consistent environments (local = staging = prod), easy to test, portable if we ever need to migrate clouds.
- **Why not serverless functions (Cloud Functions):** FastAPI is a cohesive app, not individual functions. Cloud Run serves the full container — better fit for a monolith-first architecture.

### Frontend: React Native (Expo)
- **Why not Flutter:** Smaller talent pool, Dart is niche, harder to find contributors
- **Why not pure Web:** Students live on phones — native push notifications and offline support are critical
- **Why Expo:** Managed workflow eliminates native build complexity, supports iOS + Android + Web from one codebase, free push notification service

### Backend: FastAPI (Python 3.12)
- **Why not Django:** FastAPI is faster (async), lighter, better for API-first design. Django's ORM and template system are unnecessary overhead.
- **Why not Node/Express:** Python has superior ML/data science ecosystem (scikit-learn, pandas). Study-engine is the differentiator — language should serve it.
- **Why Python 3.12:** Latest stable, performance improvements, better type hints

### Database: Cloud SQL (PostgreSQL 16)
- **Why not MongoDB:** Student data is highly relational (students → courses → assignments → grades). Joins are fundamental. Schema enforcement prevents data corruption.
- **Why not MySQL:** PostgreSQL has better JSON support (for flexible institution configs), better full-text search, and richer extension ecosystem.
- **Why Memorystore (Redis) alongside:** Session caching, rate limiting, and real-time pub/sub for notifications need sub-millisecond reads. Cloud SQL handles persistent data; Redis handles ephemeral/hot data.

### AI/ML: scikit-learn + Claude API
- **Why not PyTorch/TensorFlow:** Overkill for workload scoring and study recommendations. The v1 model is rule-based with lightweight gradient boosting — doesn't need GPU or deep learning.
- **Why scikit-learn:** Battle-tested, runs on CPU, ships in any Docker container. XGBoost/LightGBM for v2 when we have enough training data.
- **Why Claude API (future):** If we add a conversational "Ask Dio" feature, Claude provides the best reasoning for academic context. Direct API call — no framework needed.

### Email: SendGrid
- **Why not AWS SES:** We're on GCP — cross-cloud email adds latency and billing complexity.
- **Why SendGrid:** Free tier (100 emails/day), great API, widely used, easy integration from Cloud Run.
