# Dio Platform — Scalability & Cost Analysis (GCP + Docker)

## Phase Definitions

| Phase | Users | Timeframe | Infrastructure Profile |
|-------|-------|-----------|----------------------|
| **Beta** | 10-50 students | Months 1-3 | Cloud Run (scales to zero) + $300 credit |
| **Pilot** | 50-500 students (1 institution) | Months 4-6 | Cloud Run + Cloud SQL small, <$50/mo |
| **Growth** | 500-5,000 students (3-5 institutions) | Months 7-12 | Cloud Run auto-scaling + Cloud SQL HA, $150-400/mo |
| **Scale** | 5,000-50,000 students (10+ institutions) | Year 2+ | Multi-region Cloud Run + Cloud SQL replicas, $1,000-2,500/mo |

## GCP Cost Estimates by Phase

### Beta Phase (Months 1-3): ~$0/mo
GCP $300 free credit (90 days) + Cloud Run always-free tier.

| Service | Resource | Free Tier / Credit | Dio Usage | Cost |
|---------|----------|-------------------|-----------|------|
| Cloud Run | dio-api container | 2M requests/mo, 360K vCPU-sec | API serving (scales to zero) | $0 |
| Cloud Run | dio-worker container | Same pool | Background sync jobs | $0 |
| Cloud SQL | db-f1-micro PostgreSQL | $300 credit covers ~3 months | All data | $0* |
| Memorystore | Basic Redis (1GB) | $300 credit covers ~3 months | Sessions, cache | $0* |
| Cloud Storage | 5GB | 5GB always-free | Backups, assets | $0 |
| Artifact Registry | Docker images | 500MB free | 2 images | $0 |
| Cloud Build | CI/CD | 120 min/day free | Build + test | $0 |
| SendGrid | Email | 100 emails/day free | Notifications | $0 |
| Cloud Scheduler | Cron triggers | 3 jobs free | Canvas sync trigger | $0 |
| **Total** | | | | **$0/mo** |

*Cloud SQL and Memorystore are covered by $300 credit during beta. After credit exhaustion, see Pilot phase.

### Pilot Phase (Months 4-6): ~$45/mo
Post-credit, minimal viable infrastructure for one institution.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| Cloud Run | dio-api (auto-scale 0-2 instances) | $0-5 (scales to zero when idle) |
| Cloud Run | dio-worker (1 min instance) | $5 |
| Cloud SQL | db-f1-micro PostgreSQL (shared vCPU, 0.6GB) | $8 |
| Memorystore | Basic Redis (1GB) | $27 |
| Cloud Storage | 10GB | $0.20 |
| Artifact Registry | 2 images | $0.10 |
| Cloud Build | CI/CD | $0 (within free tier) |
| SendGrid | 100/day free tier | $0 |
| Cloud Scheduler | 3 cron jobs | $0 |
| Cloud Logging | Basic | $0 (first 50GB free) |
| **Total** | | **~$45/mo** |

**Alternative: Skip Memorystore in Pilot.** Use Cloud Run in-memory cache or Redis on the Cloud SQL instance (pg extension). Saves $27/mo → **$18/mo total.**

### Growth Phase (Months 7-12): ~$250/mo
Multiple institutions, need reliability and performance.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| Cloud Run | dio-api (auto-scale 1-4 instances, 1 vCPU/2GB each) | $30-60 |
| Cloud Run | dio-worker (1-2 instances) | $15-30 |
| Cloud SQL | db-custom-2-4096 PostgreSQL (2 vCPU, 4GB), HA | $80 |
| Memorystore | Standard Redis (2GB, HA) | $55 |
| Cloud Storage | 50GB + CDN | $5 |
| Cloud Armor | WAF (basic) | $5 |
| Cloud Logging + Monitoring | Enhanced | $15 |
| SendGrid | Essentials plan (50K emails/mo) | $20 |
| Secret Manager | API keys, tokens | $0.06 |
| **Total** | | **~$225-270/mo** |

### Scale Phase (Year 2+): ~$1,000-2,500/mo
Auto-scaling, multi-institution, production-grade.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| Cloud Run | dio-api (auto-scale 2-10 instances) | $60-300 |
| Cloud Run | dio-worker per institution | $30-100 |
| Cloud SQL | db-custom-4-16384, HA + read replicas | $300-500 |
| Memorystore | Standard Redis (4GB, HA, cluster) | $110 |
| Cloud CDN | Static assets + API caching | $20 |
| Cloud Armor + IAP | WAF + Identity-Aware Proxy | $30 |
| Cloud Logging + Monitoring + Trace | Full observability | $50 |
| SendGrid | Pro plan (100K emails/mo) | $90 |
| Secret Manager | Scaled | $1 |
| Cloud Pub/Sub | Event-driven module communication | $10 |
| **Total** | | **~$1,000-2,500/mo** |

## Cloud Provider Selection: GCP

### Why GCP over AWS
| Factor | GCP | AWS |
|--------|-----|-----|
| **Compute model** | Cloud Run: scales to zero, pay-per-request | EC2/ECS: runs 24/7, pay even when idle |
| **Docker-native** | Cloud Run is built for containers | ECS Fargate works but more config |
| **Free tier (compute)** | 2M requests/mo always-free | 750h t2.micro (12-month limit) |
| **$300 credit** | 90 days, covers Cloud SQL + Memorystore startup | No equivalent |
| **Auto-scaling** | Built into Cloud Run, zero config | Requires ALB + target groups + scaling policies |
| **CI/CD** | Cloud Build (120 free min/day) | CodeBuild (100 free min/mo) |
| **Simplicity** | Deploy with `gcloud run deploy` | More moving parts (ALB, security groups, IAM roles) |
| **Cost at 50 users** | ~$0/mo (scales to zero) | ~$30+/mo (EC2 always running) |

**Decision: GCP.** Cloud Run's scale-to-zero model means we pay nothing during low-traffic hours (nights, weekends, breaks). For a student app with predictable usage patterns, this is significant. Docker containers ensure we can migrate to any cloud if needed.

### Why Docker
- **Consistency:** Local dev, CI, staging, and prod all run identical containers
- **Portability:** Not locked into GCP — can deploy to AWS ECS, Azure Container Apps, or self-hosted
- **Reproducibility:** `docker compose up` gives any developer the full stack in seconds
- **Testing:** Run integration tests inside containers with real PostgreSQL + Redis
- **Autonomous dev-loop:** Claude Code can build, test, and validate inside containers

## Scalability Architecture

### Horizontal Scaling Strategy
```
Beta:     Cloud Run (scales to zero) + Cloud SQL micro + Memorystore basic
          Cost: $0/mo (credits + free tier)
                    ↓
Pilot:    Cloud Run (0-2 instances) + Cloud SQL small
          Cost: ~$45/mo
                    ↓
Growth:   Cloud Run (1-4 instances, auto-scale on CPU/memory/concurrency)
          + Cloud SQL HA (failover replica)
          + Memorystore HA
          Cost: ~$250/mo
                    ↓
Scale:    Cloud Run (2-10 instances, multi-region)
          + Cloud SQL HA + read replicas
          + Cloud Pub/Sub (event-driven architecture)
          + Cloud CDN
          Cost: ~$1-2.5K/mo
```

### Database Scaling Path
```
Beta:     Cloud SQL db-f1-micro, single zone, no HA
                    ↓
Pilot:    Cloud SQL db-f1-micro, add connection pooling (pgbouncer sidecar)
                    ↓
Growth:   Cloud SQL db-custom-2-4096, HA enabled (automatic failover)
          Partition large tables by institution_id
                    ↓
Scale:    Cloud SQL db-custom-4-16384, HA + read replicas
          Per-institution read replicas for dashboard queries
          OR AlloyDB for PostgreSQL (GCP's distributed PostgreSQL)
```

### Canvas Sync Scaling
```
10 students:    Single dio-worker, sequential sync, every 15 min, ~100 API calls/cycle
500 students:   Single dio-worker, batched sync, every 15 min, ~5,000 API calls/cycle
5,000 students: Multiple dio-worker instances (Cloud Run Jobs), staggered, ~50,000 API calls/cycle
50,000 students: Per-institution workers via Cloud Run Jobs, webhook-driven where possible
```

**Rate limit consideration:** Canvas allows 700 requests/10 seconds per token. At 5,000 students with ~10 calls each = 50,000 calls. At max rate, that's ~12 minutes. Fits in 15-minute window.

### Key Performance Targets

| Metric | Beta | Pilot | Growth | Scale |
|--------|------|-------|--------|-------|
| Dashboard load time | <2s | <1s | <500ms | <300ms |
| Study plan generation | <3s | <2s | <1s | <500ms |
| Canvas sync cycle | <5min | <10min | <15min | <15min |
| Push notification delivery | <30s | <10s | <5s | <2s |
| Cold start (Cloud Run) | <5s | <3s | N/A (min instances) | N/A |
| Uptime SLA | None | 99% | 99.5% | 99.9% |

## Cost Optimization Strategies
1. **Scale to zero** — Cloud Run charges nothing when no requests are active (nights, weekends, school breaks)
2. **Committed use discounts** — 1-year Cloud SQL commitment at Growth phase (up to 52% savings)
3. **Right-sizing** — Cloud Run auto-scales; monitor and adjust concurrency + memory limits monthly
4. **Skip Memorystore early** — use in-process cache or PostgreSQL unlogged tables for beta/pilot
5. **Cloud CDN** — cache static assets and repeat API responses at edge (reduces Cloud Run invocations)
6. **Preemptible workers** — use preemptible Cloud Run instances for Canvas sync (80% cheaper, interruptible is fine for sync)
7. **Sustained use discounts** — GCP automatically discounts instances running >25% of the month

## Cost Comparison: GCP vs AWS (Year 1)

| Month | GCP (Cloud Run + Docker) | AWS (EC2 + ECS) |
|-------|--------------------------|-----------------|
| 1-3 | $0 ($300 credit + free tier) | $0 (12-month free tier) |
| 4-6 | ~$45/mo | ~$79/mo |
| 7-12 | ~$250/mo | ~$283/mo |
| **Year 1 Total** | **~$1,635** | **~$1,935** |
| **Key difference** | Scales to zero on breaks | Runs 24/7 regardless |

GCP saves ~$300/year at baseline, more during summer/winter breaks when the student app has near-zero traffic.
