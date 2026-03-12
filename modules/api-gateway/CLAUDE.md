# Module: api-gateway

## Purpose
Central FastAPI application that routes requests to module services, handles authentication, CORS, rate limiting, and serves as the single entry point for the frontend.

## Responsibilities
- JWT authentication (issue + validate tokens)
- Request routing to module endpoints
- CORS configuration for mobile + web clients
- Rate limiting (per-user, per-endpoint)
- Request/response logging
- Health check endpoint
- API versioning (v1)

## Architecture
```
Frontend → api-gateway → student-profile
                       → canvas-sync
                       → study-engine
                       → campus-life
                       → notifications
```

In MVP, all modules run as routers within a single FastAPI process. At scale, they split into separate services behind the gateway.

## Contract
The gateway exposes ALL module contracts under a unified base URL:
- `/api/v1/students/...` → student-profile
- `/api/v1/sync/...` → canvas-sync
- `/api/v1/study/...` → study-engine
- `/api/v1/campus/...` → campus-life
- `/api/v1/notifications/...` → notifications
- `/api/v1/health` → gateway health check

## Auth Flow
```
1. Student registers → POST /api/v1/auth/register
2. Student logs in → POST /api/v1/auth/login → returns JWT
3. All subsequent requests include Authorization: Bearer {token}
4. Gateway validates JWT before routing to modules
```

## Dependencies
- All modules (routes to them)
- PostgreSQL (auth tables: users, sessions)
- Redis (rate limiting, token blacklist)

## Testing
- Test auth flow (register, login, token refresh, logout)
- Test rate limiting
- Test CORS headers
- Test invalid/expired token rejection
- Test health check

## Current Status
Not started — scaffolding only.
