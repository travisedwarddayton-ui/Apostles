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
