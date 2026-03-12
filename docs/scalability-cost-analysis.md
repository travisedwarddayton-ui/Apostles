# Dio Platform — Scalability & Cost Analysis

## Phase Definitions

| Phase | Users | Timeframe | Infrastructure Profile |
|-------|-------|-----------|----------------------|
| **Beta** | 10-50 students | Months 1-3 | Single server, free tier |
| **Pilot** | 50-500 students (1 institution) | Months 4-6 | Small instances, <$100/mo |
| **Growth** | 500-5,000 students (3-5 institutions) | Months 7-12 | Right-sized instances, $200-500/mo |
| **Scale** | 5,000-50,000 students (10+ institutions) | Year 2+ | Auto-scaling, multi-region, $1,000-3,000/mo |

## AWS Cost Estimates by Phase

### Beta Phase (Months 1-3): ~$0/mo
Entirely within AWS Free Tier (12-month free tier).

| Service | Resource | Free Tier | Dio Usage | Cost |
|---------|----------|-----------|-----------|------|
| EC2 | t2.micro (1 vCPU, 1GB RAM) | 750 hrs/mo | FastAPI + all modules | $0 |
| RDS | db.t3.micro PostgreSQL (1 vCPU, 1GB) | 750 hrs/mo | All data | $0 |
| ElastiCache | cache.t3.micro Redis | 750 hrs/mo | Sessions, cache | $0 |
| S3 | 5GB storage | 5GB, 20K GET | Static assets, backups | $0 |
| SES | Email | 62K emails/mo | Notifications | $0 |
| CloudWatch | Monitoring | Basic monitoring | Logs, alerts | $0 |
| **Total** | | | | **$0/mo** |

### Pilot Phase (Months 4-6): ~$75/mo
Outgrows free tier, right-sized for one institution.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| EC2 | t3.small (2 vCPU, 2GB RAM) | $15 |
| RDS | db.t3.small PostgreSQL (2 vCPU, 2GB) | $25 |
| ElastiCache | cache.t3.micro Redis | $12 |
| S3 | 10GB | $0.23 |
| SES | ~5,000 emails/mo | $0.50 |
| CloudWatch | Enhanced | $10 |
| ALB | Application Load Balancer | $16 |
| **Total** | | **~$79/mo** |

### Growth Phase (Months 7-12): ~$350/mo
Multiple institutions, need reliability.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| ECS Fargate | 2 tasks (1 vCPU, 2GB each) | $60 |
| RDS | db.t3.medium PostgreSQL (2 vCPU, 4GB), Multi-AZ | $100 |
| ElastiCache | cache.t3.small, 2 nodes | $35 |
| S3 | 50GB + CDN | $5 |
| SES | ~30,000 emails/mo | $3 |
| CloudWatch + X-Ray | Full observability | $25 |
| ALB | With WAF | $35 |
| Secrets Manager | API keys, tokens | $5 |
| Backups | Daily snapshots | $15 |
| **Total** | | **~$283/mo** |

### Scale Phase (Year 2+): ~$1,500-3,000/mo
Auto-scaling, multi-institution, production-grade.

| Service | Resource | Monthly Cost |
|---------|----------|-------------|
| ECS Fargate | Auto-scaling (2-8 tasks) | $120-480 |
| RDS | db.r6g.large, Multi-AZ, read replicas | $400-600 |
| ElastiCache | cache.r6g.large, cluster mode | $200 |
| S3 + CloudFront | CDN for static + media | $50 |
| SES | ~200,000 emails/mo | $20 |
| Full observability | CloudWatch, X-Ray, alarms | $75 |
| ALB + WAF + Shield | DDoS protection | $100 |
| KMS + Secrets | Encryption at rest | $30 |
| **Total** | | **~$1,500-3,000/mo** |

## Cloud Provider Selection: AWS

### Why AWS over GCP
| Factor | AWS | GCP |
|--------|-----|-----|
| Free tier | 12-month generous tier for RDS, EC2, ElastiCache | Cloud SQL has no free tier — $7+/mo from day 1 |
| PostgreSQL managed | RDS — mature, battle-tested | Cloud SQL — equivalent, slightly less tooling |
| Redis managed | ElastiCache — direct Redis | Memorystore — equivalent but more expensive |
| Push notifications | SNS + Expo | FCM + Expo (same) |
| Email | SES — 62K free/mo | No equivalent — need SendGrid ($15+/mo) |
| Education sector | Dominant in edu IT — easier institutional conversations | Less common in edu |
| Overall cost (Beta) | **$0/mo for 12 months** | **$25+/mo from day 1** |

**Decision: AWS.** The free tier alone saves $300+ in the first year. Education sector familiarity helps partnership conversations with Heritage and future institutions.

### Why Not Self-Hosted / VPS
- Managed database (RDS) eliminates backup/failover ops work
- Managed Redis (ElastiCache) eliminates persistence/cluster ops
- AWS handles security patches, compliance certifications (FERPA-relevant)
- Travis's time is better spent building features than managing servers

## Scalability Architecture

### Horizontal Scaling Strategy
```
Beta:     1 EC2 instance running everything (monolith)
                    ↓
Pilot:    1 EC2 + managed RDS + managed Redis (offload data)
                    ↓
Growth:   ECS Fargate tasks (containerized, auto-scaling by CPU/memory)
          + RDS Multi-AZ (high availability)
          + ElastiCache cluster (cache scaling)
                    ↓
Scale:    ECS auto-scaling (2-8 tasks based on load)
          + RDS read replicas (read-heavy workload: dashboards)
          + CloudFront CDN (static assets)
          + Regional deployment (if multi-timezone institutions)
```

### Database Scaling Path
```
Beta:     Single PostgreSQL instance, all tables, no partitioning
                    ↓
Pilot:    Add connection pooling (PgBouncer), optimize queries, add indexes
                    ↓
Growth:   Multi-AZ for availability, read replica for dashboards
          Partition large tables by institution_id
                    ↓
Scale:    Sharding by institution (each institution's data on own schema)
          OR move to Citus for distributed PostgreSQL
```

### Canvas Sync Scaling
```
10 students:    Sequential sync, every 15 min, ~100 API calls/cycle
500 students:   Batched sync, every 15 min, ~5,000 API calls/cycle
5,000 students: Worker pool (Celery/ARQ), staggered sync, ~50,000 API calls/cycle
50,000 students: Per-institution sync workers, webhook-driven where possible
```

**Rate limit consideration:** Canvas allows 700 requests/10 seconds per token. At 5,000 students with ~10 calls each = 50,000 calls. At max rate, that's ~12 minutes. Fits in 15-minute window.

### Key Performance Targets

| Metric | Beta | Pilot | Growth | Scale |
|--------|------|-------|--------|-------|
| Dashboard load time | <2s | <1s | <500ms | <300ms |
| Study plan generation | <3s | <2s | <1s | <500ms |
| Canvas sync cycle | <5min | <10min | <15min | <15min |
| Push notification delivery | <30s | <10s | <5s | <2s |
| Uptime SLA | None | 99% | 99.5% | 99.9% |

## Cost Optimization Strategies
1. **Start on free tier** — don't provision what you don't need
2. **Reserved instances** — commit to 1-year RDS reserved at Growth phase (40% savings)
3. **Spot instances** — use for Canvas sync workers (interruptible, 70% savings)
4. **Right-sizing** — monitor and downsize underutilized resources monthly
5. **Caching** — aggressive Redis caching reduces database load and instance size needs
6. **CDN** — CloudFront for static assets reduces server load at Scale
