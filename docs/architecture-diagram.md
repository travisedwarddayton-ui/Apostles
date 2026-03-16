# Dio Platform — Technical Architecture

## System Overview

```mermaid
graph TB
    subgraph CLIENT["Client Layer"]
        iOS["iOS App<br/>(Expo)"]
        Android["Android App<br/>(Expo)"]
        Web["Web App<br/>(Expo Web)"]
    end

    subgraph GCP["GCP Cloud Run"]
        subgraph API_CONTAINER["Container: dio-api"]
            GW["API Gateway<br/>FastAPI"]
            AUTH["JWT Auth<br/>15m access / 7d refresh"]
            CORS["CORS"]
            RATE["Rate Limiting<br/>(Redis-backed)"]
        end

        subgraph WORKER_CONTAINER["Container: dio-worker"]
            CS["canvas-sync<br/>(every 15 min)"]
            SE["study-engine<br/>(on-demand)"]
            NF["notifications<br/>(triggered)"]
        end

        AR["Artifact Registry<br/>dio-platform images"]
    end

    subgraph MODULES["Service Modules"]
        SP["student-profile<br/>CRUD / FERPA Audit<br/>LMS Mapping"]
        CSM["canvas-sync<br/>OAuth2 / Data Norm<br/>Rate Limit Handling"]
        SEM["study-engine<br/>Workload Scoring<br/>Nudge Generation<br/>Study Plans"]
        CL["campus-life<br/>Dining / Events<br/>Building Hours"]
        NFM["notifications<br/>Push (Expo) / Email<br/>(SendGrid) / Prefs"]
    end

    subgraph DATA["Data Layer (GCP Managed)"]
        PG[("Cloud SQL<br/>PostgreSQL 16<br/>─────────────<br/>students / courses<br/>assignments / grades<br/>exams / nudges<br/>audit_log / prefs")]
        RD[("Memorystore<br/>Redis 7<br/>─────────────<br/>Sessions<br/>Rate Limits<br/>Cache")]
        GCS[("Cloud Storage<br/>Backups / Assets")]
    end

    subgraph EXTERNAL["External Services"]
        CANVAS["Canvas LMS API<br/>OAuth2"]
        EXPO_PUSH["Expo Push<br/>Service"]
        SG["SendGrid<br/>Email"]
        DINING_API["Dining APIs<br/>(Phase 2)"]
    end

    iOS & Android & Web -->|"HTTPS / JWT"| GW
    GW --> AUTH
    GW --> CORS
    GW --> RATE

    GW -->|"/api/v1/students/*"| SP
    GW -->|"/api/v1/sync/*"| CSM
    GW -->|"/api/v1/study/*"| SEM
    GW -->|"/api/v1/campus/*"| CL
    GW -->|"/api/v1/notifications/*"| NFM

    CS --> CSM
    SE --> SEM
    NF --> NFM

    SP --> PG
    CSM --> PG
    SEM --> PG
    CL --> PG
    NFM --> PG

    RATE --> RD
    SEM --> RD
    GW --> RD

    PG --> GCS

    CSM -->|"OAuth2 + REST"| CANVAS
    NFM -->|"Push"| EXPO_PUSH
    NFM -->|"Email"| SG
    CL -->|"Adapters"| DINING_API
```

## Data Flow: Student Opens App

```mermaid
sequenceDiagram
    participant S as Student (App)
    participant GW as API Gateway
    participant SE as Study Engine
    participant DB as PostgreSQL
    participant RD as Redis

    S->>GW: GET /api/v1/study/students/{id}/study-plan
    GW->>GW: Validate JWT
    GW->>RD: Check rate limit
    GW->>SE: Route request
    SE->>DB: Query courses, assignments, exams
    DB-->>SE: Academic data
    SE->>SE: Calculate workload scores
    SE->>SE: Generate study plan
    SE-->>GW: Study plan JSON
    GW-->>S: 200 OK + study plan
    S->>S: Render dashboard
```

## Data Flow: Canvas Sync (Background)

```mermaid
sequenceDiagram
    participant SCH as Cloud Scheduler
    participant W as dio-worker
    participant CS as Canvas Sync
    participant CANVAS as Canvas LMS API
    participant DB as PostgreSQL
    participant SE as Study Engine
    participant NF as Notifications
    participant ST as Student (Phone)

    SCH->>W: Trigger (every 15 min)
    W->>CS: Run sync for all active students

    loop Each student with linked Canvas
        CS->>DB: Get OAuth2 token
        CS->>CANVAS: GET /courses
        CANVAS-->>CS: Courses JSON
        CS->>CANVAS: GET /assignments
        CANVAS-->>CS: Assignments JSON
        CS->>CANVAS: GET /calendar_events
        CANVAS-->>CS: Exams JSON
        CS->>CS: Normalize data
        CS->>DB: Upsert (courses, assignments, exams, grades)
        CS->>CS: Detect changes vs last sync
    end

    alt Material change detected
        CS->>SE: Trigger recalculation
        SE->>DB: Read updated academic data
        SE->>SE: Recalculate workload + nudges
        SE->>DB: Write updated study plan + nudges
        SE->>NF: Send nudge
        NF->>ST: Push notification
    end

    CS->>DB: Update sync_status (timestamp, result)
```

## Authentication Flow

```mermaid
sequenceDiagram
    participant S as Student
    participant GW as API Gateway
    participant DB as PostgreSQL

    Note over S,DB: Registration
    S->>GW: POST /auth/register {email, password, name}
    GW->>GW: Hash password (passlib)
    GW->>DB: INSERT student record
    DB-->>GW: Created
    GW-->>S: 201 Created

    Note over S,DB: Login
    S->>GW: POST /auth/login {email, password}
    GW->>DB: SELECT student by email
    GW->>GW: Verify password hash
    GW->>GW: Generate JWT (python-jose)
    GW-->>S: {access_token (15m), refresh_token (7d)}

    Note over S,DB: Authenticated Request
    S->>GW: GET /api/v1/students/me [Bearer token]
    GW->>GW: Decode + validate JWT
    GW->>DB: Fetch student data
    GW-->>S: 200 OK + student profile

    Note over S,DB: Token Refresh
    S->>GW: POST /auth/refresh {refresh_token}
    GW->>GW: Validate refresh token
    GW-->>S: New {access_token (15m)}
```

## Module Communication (MVP)

```mermaid
graph LR
    subgraph WRITES["Write Path"]
        SP_W["student-profile"] -->|writes| DB[("PostgreSQL")]
        CS_W["canvas-sync"] -->|writes| DB
        SE_W["study-engine"] -->|writes| DB
    end

    subgraph READS["Read Path"]
        DB -->|reads| CS_R["canvas-sync"]
        DB -->|reads| SE_R["study-engine"]
        DB -->|reads| CL_R["campus-life"]
    end

    SE_CALL["study-engine"] -->|"direct call"| NF["notifications"]

    style DB fill:#336791,color:#fff
```

## CI/CD Pipeline

```mermaid
graph LR
    PR["Push / PR"] --> CB["Cloud Build"]
    CB --> LINT["Ruff Lint"]
    CB --> TEST["Pytest"]
    CB --> BUILD["Docker Build<br/>dio-api + dio-worker"]
    LINT --> GATE{All Green?}
    TEST --> GATE
    BUILD --> GATE
    GATE -->|Yes| REG["Artifact Registry"]
    REG --> STAGING["Deploy to<br/>Cloud Run (Staging)"]
    STAGING --> SMOKE["Smoke Tests"]
    SMOKE --> MANUAL{"Manual Gate"}
    MANUAL -->|Approve| PROD["Deploy to<br/>Cloud Run (Prod)"]
    GATE -->|No| FAIL["Block Merge"]
```

## Infrastructure (GCP)

```mermaid
graph TB
    subgraph GCP_PROJECT["GCP Project: dio-platform"]
        subgraph COMPUTE["Compute"]
            CR_API["Cloud Run<br/>dio-api<br/>(scales to zero)"]
            CR_WORKER["Cloud Run Jobs<br/>dio-worker<br/>(scheduled)"]
            SCHED["Cloud Scheduler<br/>every 15 min"]
        end

        subgraph STORAGE["Storage"]
            SQL[("Cloud SQL<br/>PostgreSQL 16<br/>micro → standard")]
            REDIS[("Memorystore<br/>Redis 7<br/>basic tier")]
            GCS[("Cloud Storage<br/>backups")]
        end

        subgraph CICD["CI/CD"]
            CB["Cloud Build"]
            AR["Artifact Registry"]
            SM["Secret Manager"]
        end

        subgraph MONITORING["Monitoring"]
            LOG["Cloud Logging"]
            MON["Cloud Monitoring"]
            ALERT["Alerting"]
        end
    end

    SCHED -->|trigger| CR_WORKER
    CR_API --> SQL
    CR_API --> REDIS
    CR_WORKER --> SQL
    CB --> AR
    AR --> CR_API
    AR --> CR_WORKER
    SM --> CR_API
    SM --> CR_WORKER
    CR_API --> LOG
    CR_WORKER --> LOG
    LOG --> MON
    MON --> ALERT
    SQL -->|"daily backup"| GCS
```

## Microservices Architecture (Docker)

```mermaid
graph TB
    subgraph CLIENT["Client Layer"]
        iOS["iOS App<br/>(Expo)"]
        Android["Android App<br/>(Expo)"]
        Web["Web App<br/>(Expo Web)"]
    end

    subgraph DOCKER["Docker Network: dio-network"]
        subgraph GATEWAY["dio-gateway :8000"]
            GW["API Gateway<br/>FastAPI<br/>JWT / CORS / Rate Limit"]
        end

        subgraph SERVICES["Microservices (Cloud Run)"]
            SP["dio-profile :8001<br/>──────────────<br/>Student Profile<br/>CRUD / FERPA Audit<br/>LMS Account Linking"]
            CS["dio-canvas :8002<br/>──────────────<br/>Canvas Sync<br/>OAuth2 / Data Norm<br/>Periodic Sync Worker"]
            SE["dio-study :8003<br/>──────────────<br/>Study Engine<br/>Workload Scoring<br/>Nudge Generation"]
            NF["dio-notify :8004<br/>──────────────<br/>Notifications<br/>Push (Expo)<br/>Email (SendGrid)"]
            CL["dio-campus :8005<br/>──────────────<br/>Campus Life<br/>Dining / Events<br/>Building Hours"]
        end

        subgraph MESSAGING["Event Bus"]
            PS["Cloud Pub/Sub<br/>──────────────<br/>canvas.sync.completed<br/>study.nudge.created<br/>student.registered"]
        end

        subgraph DATA["Data Layer"]
            PG[("PostgreSQL 16<br/>:5432")]
            RD[("Redis 7<br/>:6379")]
        end
    end

    subgraph EXTERNAL["External Services"]
        CANVAS["Canvas LMS API"]
        EXPO_PUSH["Expo Push"]
        SG["SendGrid"]
    end

    iOS & Android & Web -->|"HTTPS / JWT"| GW

    GW -->|"/api/v1/students/*"| SP
    GW -->|"/api/v1/sync/*"| CS
    GW -->|"/api/v1/study/*"| SE
    GW -->|"/api/v1/notifications/*"| NF
    GW -->|"/api/v1/campus/*"| CL

    CS -->|"publish: canvas.sync.completed"| PS
    PS -->|"subscribe"| SE
    SE -->|"publish: study.nudge.created"| PS
    PS -->|"subscribe"| NF

    SP --> PG
    CS --> PG
    SE --> PG
    NF --> PG
    CL --> PG

    GW --> RD
    SE --> RD

    CS --> CANVAS
    NF --> EXPO_PUSH
    NF --> SG

    style GW fill:#2563eb,color:#fff
    style PS fill:#f59e0b,color:#000
    style PG fill:#336791,color:#fff
    style RD fill:#dc2626,color:#fff
```

## Docker Compose — Service Topology

```mermaid
graph LR
    subgraph COMPOSE["docker-compose.yml"]
        direction TB
        subgraph TIER1["Tier 1: Infrastructure"]
            PG[("postgres<br/>:5432<br/>PostgreSQL 16")]
            RD[("redis<br/>:6379<br/>Redis 7")]
        end

        subgraph TIER2["Tier 2: Services"]
            SP["dio-profile<br/>:8001<br/>Dockerfile.profile"]
            CS["dio-canvas<br/>:8002<br/>Dockerfile.canvas"]
            SE["dio-study<br/>:8003<br/>Dockerfile.study"]
            NF["dio-notify<br/>:8004<br/>Dockerfile.notify"]
            CL["dio-campus<br/>:8005<br/>Dockerfile.campus"]
        end

        subgraph TIER3["Tier 3: Gateway"]
            GW["dio-gateway<br/>:8000<br/>Dockerfile.gateway"]
        end

        subgraph TIER4["Tier 4: Workers"]
            SYNC["dio-sync-worker<br/>Canvas sync cron<br/>(every 15 min)"]
            NUDGE["dio-nudge-worker<br/>Nudge scheduler<br/>(process queue)"]
        end
    end

    PG --- SP & CS & SE & NF & CL
    RD --- GW & SE
    GW --- SP & CS & SE & NF & CL
    CS --- SYNC
    SE --- NUDGE

    style PG fill:#336791,color:#fff
    style RD fill:#dc2626,color:#fff
    style GW fill:#2563eb,color:#fff
    style SYNC fill:#7c3aed,color:#fff
    style NUDGE fill:#7c3aed,color:#fff
```

## Inter-Service Communication

```mermaid
sequenceDiagram
    participant SCH as Cloud Scheduler
    participant CS as dio-canvas :8002
    participant PS as Pub/Sub
    participant SE as dio-study :8003
    participant NF as dio-notify :8004
    participant SP as dio-profile :8001
    participant DB as PostgreSQL
    participant ST as Student (Phone)

    Note over SCH,ST: Event-Driven Microservice Flow

    SCH->>CS: Trigger sync job
    CS->>SP: GET /internal/students?lms_linked=true
    SP-->>CS: Student list + encrypted tokens
    CS->>CS: Pull from Canvas API
    CS->>DB: Upsert academic data
    CS->>PS: publish(canvas.sync.completed, {student_id, changes})

    PS->>SE: deliver(canvas.sync.completed)
    SE->>DB: Read updated courses, assignments
    SE->>SE: Recalculate workload scores
    SE->>DB: Write study plan + nudges
    SE->>PS: publish(study.nudge.created, {student_id, nudge})

    PS->>NF: deliver(study.nudge.created)
    NF->>SP: GET /internal/students/{id}/notification-prefs
    SP-->>NF: Prefs (push=true, quiet_start=22:00)
    NF->>NF: Check quiet hours
    NF->>ST: Push notification via Expo
    NF->>DB: Log delivery status
```

## Service Discovery & Internal API

```mermaid
graph TB
    subgraph GATEWAY["dio-gateway (public)"]
        PUB_API["Public API<br/>JWT required<br/>Rate limited"]
    end

    subgraph INTERNAL["Internal Network (private)"]
        direction LR
        SP_INT["dio-profile<br/>/internal/students/*<br/>/internal/institutions/*"]
        CS_INT["dio-canvas<br/>/internal/sync/status<br/>/internal/sync/trigger"]
        SE_INT["dio-study<br/>/internal/recalculate<br/>/internal/nudges/pending"]
        NF_INT["dio-notify<br/>/internal/send<br/>/internal/delivery-status"]
        CL_INT["dio-campus<br/>/internal/dining/*<br/>/internal/events/*"]
    end

    PUB_API -->|"proxy + auth"| SP_INT & CS_INT & SE_INT & NF_INT & CL_INT

    SE_INT -->|"HTTP"| SP_INT
    CS_INT -->|"HTTP"| SP_INT
    NF_INT -->|"HTTP"| SP_INT

    subgraph EVENTS["Pub/Sub Topics"]
        T1["canvas.sync.completed"]
        T2["study.nudge.created"]
        T3["student.registered"]
        T4["notification.delivered"]
    end

    CS_INT -->|publish| T1
    SE_INT -->|publish| T2
    SP_INT -->|publish| T3
    NF_INT -->|publish| T4

    T1 -->|subscribe| SE_INT
    T2 -->|subscribe| NF_INT
    T3 -->|subscribe| CS_INT
    T4 -->|subscribe| SE_INT

    style PUB_API fill:#2563eb,color:#fff
    style T1 fill:#f59e0b,color:#000
    style T2 fill:#f59e0b,color:#000
    style T3 fill:#f59e0b,color:#000
    style T4 fill:#f59e0b,color:#000
```

## Container Build & Deploy Pipeline (Microservices)

```mermaid
graph TB
    PR["Push / PR"] --> CB["Cloud Build"]

    CB --> B1["Build dio-gateway"]
    CB --> B2["Build dio-profile"]
    CB --> B3["Build dio-canvas"]
    CB --> B4["Build dio-study"]
    CB --> B5["Build dio-notify"]
    CB --> B6["Build dio-campus"]

    B1 & B2 & B3 & B4 & B5 & B6 --> TEST["Run Tests<br/>(per-service + integration)"]

    TEST --> GATE{All Green?}
    GATE -->|No| FAIL["Block Merge"]
    GATE -->|Yes| REG["Artifact Registry<br/>6 images tagged"]

    REG --> S1["Cloud Run<br/>dio-gateway"]
    REG --> S2["Cloud Run<br/>dio-profile"]
    REG --> S3["Cloud Run<br/>dio-canvas"]
    REG --> S4["Cloud Run<br/>dio-study"]
    REG --> S5["Cloud Run<br/>dio-notify"]
    REG --> S6["Cloud Run<br/>dio-campus"]

    S1 & S2 & S3 & S4 & S5 & S6 --> SMOKE["Smoke Tests<br/>(health + integration)"]
    SMOKE --> MANUAL{"Manual Gate"}
    MANUAL -->|Approve| PROD["Promote all<br/>to Production"]

    style GATE fill:#dc2626,color:#fff
    style PROD fill:#16a34a,color:#fff
```

## GCP Infrastructure (Microservices)

```mermaid
graph TB
    subgraph GCP["GCP Project: dio-platform"]
        subgraph COMPUTE["Cloud Run Services"]
            CR_GW["dio-gateway<br/>256MB / 1 CPU<br/>scales 0→10"]
            CR_SP["dio-profile<br/>256MB / 1 CPU<br/>scales 0→5"]
            CR_CS["dio-canvas<br/>512MB / 1 CPU<br/>scales 0→3"]
            CR_SE["dio-study<br/>512MB / 1 CPU<br/>scales 0→5"]
            CR_NF["dio-notify<br/>256MB / 0.5 CPU<br/>scales 0→3"]
            CR_CL["dio-campus<br/>256MB / 0.5 CPU<br/>scales 0→2"]
        end

        subgraph WORKERS["Cloud Run Jobs"]
            J_SYNC["dio-sync-job<br/>triggered by<br/>Cloud Scheduler"]
            J_NUDGE["dio-nudge-job<br/>triggered by<br/>Pub/Sub"]
        end

        subgraph MESSAGING["Pub/Sub"]
            T1["canvas.sync.completed"]
            T2["study.nudge.created"]
            T3["student.registered"]
            T4["notification.delivered"]
        end

        subgraph STORAGE["Managed Data"]
            SQL[("Cloud SQL<br/>PostgreSQL 16")]
            REDIS[("Memorystore<br/>Redis 7")]
            GCS[("Cloud Storage")]
        end

        subgraph INFRA["Platform"]
            SCHED["Cloud Scheduler"]
            AR["Artifact Registry<br/>6 service images"]
            SM["Secret Manager"]
            CB["Cloud Build"]
            LB["Cloud Load Balancer<br/>+ Cloud CDN"]
        end

        subgraph OBS["Observability"]
            LOG["Cloud Logging"]
            MON["Cloud Monitoring"]
            TRACE["Cloud Trace"]
            ALERT["Alerting"]
        end
    end

    LB --> CR_GW
    CR_GW --> CR_SP & CR_CS & CR_SE & CR_NF & CR_CL
    SCHED --> J_SYNC
    J_SYNC --> CR_CS

    CR_CS -->|publish| T1
    T1 -->|trigger| CR_SE
    CR_SE -->|publish| T2
    T2 -->|trigger| J_NUDGE
    J_NUDGE --> CR_NF

    CR_SP & CR_CS & CR_SE & CR_NF & CR_CL --> SQL
    CR_GW & CR_SE --> REDIS
    SQL -->|backup| GCS
    SM --> CR_GW & CR_SP & CR_CS & CR_SE & CR_NF & CR_CL
    CB --> AR

    CR_GW & CR_SP & CR_CS & CR_SE & CR_NF & CR_CL --> LOG
    LOG --> MON --> TRACE
    MON --> ALERT

    style LB fill:#2563eb,color:#fff
    style T1 fill:#f59e0b,color:#000
    style T2 fill:#f59e0b,color:#000
    style T3 fill:#f59e0b,color:#000
    style T4 fill:#f59e0b,color:#000
    style SQL fill:#336791,color:#fff
    style REDIS fill:#dc2626,color:#fff
```

## Monolith vs Microservices — Migration Path

```mermaid
graph LR
    subgraph PHASE1["Phase 1: MVP (Months 1-3)"]
        direction TB
        M_API["dio-api<br/>All modules in one container"]
        M_WORKER["dio-worker<br/>Background jobs"]
        M_DB[("Shared PostgreSQL")]
        M_API --> M_DB
        M_WORKER --> M_DB
    end

    subgraph PHASE2["Phase 2: Split (Months 4-6)"]
        direction TB
        S_GW["dio-gateway"]
        S_SP["dio-profile"]
        S_CS["dio-canvas"]
        S_SE["dio-study"]
        S_NF["dio-notify"]
        S_CL["dio-campus"]
        S_DB[("Shared PostgreSQL")]
        S_PS["Pub/Sub"]
        S_GW --> S_SP & S_CS & S_SE & S_NF & S_CL
        S_CS -->|event| S_PS -->|event| S_SE
        S_SP & S_CS & S_SE & S_NF & S_CL --> S_DB
    end

    subgraph PHASE3["Phase 3: Scale (Year 2+)"]
        direction TB
        F_GW["dio-gateway<br/>+ Load Balancer"]
        F_SP["dio-profile<br/>own DB"]
        F_CS["dio-canvas<br/>own DB"]
        F_SE["dio-study<br/>own DB + ML"]
        F_NF["dio-notify<br/>own queue"]
        F_CL["dio-campus<br/>own cache"]
        F_PS["Pub/Sub<br/>all events"]
        F_GW --> F_SP & F_CS & F_SE & F_NF & F_CL
        F_SP & F_CS & F_SE & F_NF & F_CL --> F_PS
    end

    PHASE1 -->|"Extract services<br/>one at a time"| PHASE2
    PHASE2 -->|"Per-service DBs<br/>event sourcing"| PHASE3

    style M_API fill:#6b7280,color:#fff
    style S_GW fill:#2563eb,color:#fff
    style F_GW fill:#16a34a,color:#fff
```

## Data Model (Core Tables)

```mermaid
erDiagram
    INSTITUTIONS ||--o{ STUDENTS : "enrolls"
    STUDENTS ||--o{ LMS_ACCOUNTS : "links"
    STUDENTS ||--o{ COURSES : "enrolls in"
    COURSES ||--o{ ASSIGNMENTS : "contains"
    COURSES ||--o{ EXAMS : "schedules"
    COURSES ||--o{ GRADES : "records"
    STUDENTS ||--o{ STUDY_NUDGES : "receives"
    STUDENTS ||--o{ NOTIFICATIONS : "receives"
    STUDENTS ||--o{ NOTIFICATION_PREFS : "configures"

    INSTITUTIONS {
        uuid id PK
        string name
        string lms_type
        string lms_base_url
        string sis_type
    }

    STUDENTS {
        uuid id PK
        uuid institution_id FK
        string email
        string first_name
        string last_name
        string academic_year
        string major
        timestamp created_at
        timestamp updated_at
    }

    LMS_ACCOUNTS {
        uuid id PK
        uuid student_id FK
        string lms_type
        string lms_user_id
        bytea access_token "Fernet encrypted"
        timestamp token_expires
    }

    COURSES {
        uuid id PK
        uuid student_id FK
        string canvas_id
        string name
        json schedule "day/time/location"
    }

    ASSIGNMENTS {
        uuid id PK
        uuid course_id FK
        string title
        timestamp due_at
        float points_possible
        float grade_weight
        string submission_status
    }

    EXAMS {
        uuid id PK
        uuid course_id FK
        string title
        timestamp exam_date
        json topics
        float grade_weight
    }

    GRADES {
        uuid id PK
        uuid course_id FK
        uuid student_id FK
        float current_score
        string letter_grade
    }

    STUDY_NUDGES {
        uuid id PK
        uuid student_id FK
        string title
        string body
        string priority "high/normal/low"
        float recommended_hours
        timestamp scheduled_at
        string status "pending/sent/dismissed"
    }

    NOTIFICATIONS {
        uuid id PK
        uuid student_id FK
        string type "push/email"
        string title
        string body
        string status "sent/delivered/opened/dismissed/failed"
        timestamp sent_at
    }

    NOTIFICATION_PREFS {
        uuid id PK
        uuid student_id FK
        boolean push_enabled
        boolean email_enabled
        time quiet_start "default 22:00"
        time quiet_end "default 07:00"
        string timezone
    }

    SYNC_STATUS {
        uuid id PK
        uuid student_id FK
        timestamp last_sync
        string result "success/error"
        text error_detail
    }

    AUDIT_LOG {
        uuid id PK
        uuid student_id FK
        string action
        string resource
        jsonb details
        timestamp created_at
    }
```
