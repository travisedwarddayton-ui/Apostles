# Architecture Spec — Multi-Tenant Login Session Isolation

**Status:** DRAFT — for sign-off (architect: Travis). No implementation until approved.
**Date:** 2026-06-04
**Owner:** agents microservice (`agents/`)
**Supersedes the relevant parts of:** `docs/engineering/login_graph_design.md` §6 (session/browser model)

---

## 0. Why this spec exists

The login flow fails at the Microsoft "Pick an account" page. That is a **symptom**.
The **root cause** is that every login shares one browser and one cookie context
(`browser.ts:getBrowser()` singleton → `server.ts` `browser.newPage()` on the
**default** context → no isolation, no teardown). At 10k students this is a
multi-tenant **security** breach (cross-student cookie bleed), not idempotent, and
not scalable. This spec replaces the single-shared-browser model with **per-login
isolation on a horizontally scalable browser pool**.

The account-picker classifier patch is explicitly **rejected** as a band-aid: with
isolation, a fresh context has no remembered account, so the picker never appears.

---

## 1. Gate against the 8 hard rules (acceptance contract)

Every requirement below traces to a hard rule. A design that fails any of these is
rejected.

| # | Rule | This spec guarantees |
|---|------|----------------------|
| 1 | **Idempotency** | Every login starts from an empty, isolated context → identical start state → re-runnable; MFA is resumable via checkpoint; a student with a valid session converges (reuse/refresh, no duplicate). |
| 2 | **Scalability** | Pool of stateless browser workers × bounded contexts; horizontal autoscale; bounded queue + backpressure for term-start bursts. |
| 3 | **Modularity** | Four decoupled components with explicit contracts (Pool, SessionManager, LoginGraph, SessionStore); data (cookies) decoupled from logic (graph). |
| 4 | **LangGraph-first** | Login *reasoning* stays the existing LoginGraph. Resource lifecycle (acquire→run→harvest→release) is deterministic infra — modeled as an explicit state machine, NOT a spurious LLM graph. See §7. |
| 5 | **No band-aids** | Picker handled by isolation, not a classifier hack. No hardcoded ids/accounts. Root cause fixed. |
| 6 | **Security** | Ephemeral per-student context, closed after use; zero cross-tenant cookie bleed; passwords never persisted; sessions encrypted at rest, keyed per student, TTL-purged; egress-restricted workers. |
| 7 | **Operationalisation** | Metrics/traces/screenshots; pool health; context-leak GC; resource caps; feature-flagged rollout; documented failure modes + runbook. |
| 8 | **Microservice** | Browser Pool is an independently deployable, autoscalable service with a clean contract; the login API is stateless and replicated. |

---

## 2. Goals / Non-goals

**Goals**
- Per-login browser isolation (no shared cookie/account state, ever).
- Correct, secure behaviour for 10k students with bursty concurrency.
- End-to-end isolation: post-login scraping also runs per-student isolated.
- Keep the existing LoginGraph reasoning intact.

**Non-goals**
- Changing the IdP/MFA flows themselves (Microsoft Entra, Duo SMS-OTP) — those stay.
- Re-platforming OpenClaw's internals; we treat browser workers as a pooled resource.
- The Hivemind billing outage (separate, unrelated).

---

## 3. Current state (what we're replacing)

```
server.ts /session/login
   └─ getBrowser()  ── singleton _agentBrowser ── puppeteer.connect(OPENCLAW_CDP_URL)   [ONE shared browser]
   └─ browser.newPage()                                                                  [DEFAULT context — shared cookies]
   └─ LoginGraph.run(page)                                                                [reasoning OK]
   └─ (no createBrowserContext, no clearCookies, no context.close)                        [no isolation, no teardown]
```
Failure chain: shared default context retains Student A's MS account → Student B's
login shows "Pick an account" → classifier returns `redirect_settle` → 12 retries →
`NO_LOGIN_FORM`. Worse than the visible error: A and B share an auth context.

---

## 4. Target architecture

```
            ┌─────────────────────────── agents microservice (stateless, replicated) ───────────────────────────┐
 client ──► │  Login API  ──►  SessionManager  ──►  LoginGraph (LangGraph, unchanged)                            │
            │                      │  acquire/release                                                            │
            └──────────────────────┼─────────────────────────────────────────────────────────────────────────┘
                                   ▼
                         ┌──────────────────┐         ┌─────────────────────────┐
                         │   Browser Pool   │ ──────► │  Browser Worker (Chrome) │  × N  (autoscaled)
                         │  (service)       │         │   ├─ IsolatedContext     │  × K  (ephemeral, per login)
                         └──────────────────┘         └─────────────────────────┘
                                   ▲                                  │ harvest cookies
                                   │                                  ▼
                         ┌──────────────────┐         ┌─────────────────────────┐
                         │  SessionStore    │ ◄────── │  encrypted cookies,      │
                         │ (per student,    │         │  keyed by studentEmail,  │
                         │  TTL, encrypted) │         │  TTL = session lifetime  │
                         └──────────────────┘         └─────────────────────────┘
```

### 4.1 Components & contracts

**BrowserPool** (microservice / module — rule #8)
- `acquire(opts) → IsolatedContext` — returns a **fresh** `BrowserContext`
  (`browser.createBrowserContext()`), empty cookies/storage, from a healthy worker
  with spare capacity; queues with bounded wait if at capacity.
- `IsolatedContext.newPage() → Page`
- `IsolatedContext.close()` — destroys ALL state for that context (the teardown
  guarantee). Idempotent.
- `health() → {workers, capacity, inUse, queueDepth}`
- Internals: tracks N workers × K contexts; recycles a worker after R contexts to
  bound leaks; reconnect-on-CDP-drop; never hands out the default context.

**SessionManager** (orchestration — rule #3, #1)
- `login(req) → {authenticated | mfa_pending | error}` — owns the per-login
  lifecycle state machine (§7). Acquires a context, runs the graph, harvests,
  releases. Holds MFA-pending contexts keyed by student with a TTL.
- `confirm(studentEmail) / smsCode(studentEmail, code)` — resume the SAME held
  context for that student.

**LoginGraph** (existing — rule #4) — unchanged reasoning; takes a `Page`, returns
an `Outcome`. The picker disappears (fresh context), so **no classifier change is
shipped**.

**SessionStore** (data — rule #6)
- `put(studentEmail, cookies, ttl)` — encrypt at rest, key by student.
- `get(studentEmail) → cookies | null`
- `purge(studentEmail)` / TTL auto-expiry.
- This replaces leaving cookies resident in a shared browser. (Backed by the
  existing `:PortalSession` store, hardened with encryption + TTL.)

### 4.2 Login sequence (happy path)

```
1. API /session/login(studentEmail, password, portalUrl)
2. SessionManager: ctx = Pool.acquire()            # fresh, empty
3. page = ctx.newPage(); LoginGraph.run(page, input)
4. Outcome = authenticated
5. cookies = harvest(ctx, domains=[lms, sso])       # this student only
6. SessionStore.put(studentEmail, encrypt(cookies), ttl)
7. Pool.release(ctx)  →  ctx.close()                # teardown guarantee
8. return {authenticated}
```

### 4.3 MFA-pending sequence (resumable — rule #1)

```
3'. Outcome = mfa_pending
4'. SessionManager.hold(studentEmail, ctx, sessionId, ttl)   # context stays alive, keyed
5'. return {mfa_pending}
... client POSTs /session/confirm or /session/sms-code ...
6'. resume the SAME ctx; LoginGraph continues from checkpoint (SqliteSaver)
7'. on success → harvest + store + ctx.close(); on TTL → GC force-closes ctx
```

### 4.4 Post-login scraping (closes the OpenClaw tension — rule #6)

The current "one shared browser for login + scraping" choice (made to avoid a
"second Duo") is **reversed**: scraping loads the student's **stored cookies** into
its **own** isolated context. No re-auth (cookies are valid), so no second Duo, and
full per-student isolation end-to-end. Cookies-as-portable-session is the correct
multi-tenant pattern.

---

## 5. Scalability model (rule #2)

- **Capacity** = N workers × K contexts/worker (K bounded by RAM, ~5–15). Login is
  CPU/RAM-bound per context.
- **Autoscale** workers on queue depth / pending-login rate (term-start spikes).
- **Backpressure**: requests beyond capacity queue with a bounded wait; on timeout
  the API returns a `queued`/`retry-after` state rather than failing — the client
  polls (same shape as the existing mfa_pending poll).
- **Statelessness**: workers hold no student state (contexts are ephemeral), so they
  are interchangeable and horizontally scalable; the API + SessionManager are
  stateless and replicated behind a load balancer; held MFA contexts are the only
  per-student affinity (sticky by student for the brief MFA window, GC'd on TTL).

**Sizing note (for sign-off):** pick K and target P95 login time, then N =
ceil(peak_concurrent_logins / K) + headroom. Peak concurrency to be estimated from
enrolment cohort + term-start window. **Open question Q3.**

---

## 6. Security (rule #6)

- **Isolation:** ephemeral `BrowserContext` per login; default context never used;
  `ctx.close()` guaranteed on every path (success, error, TTL).
- **No cross-tenant bleed:** harvest only the student's own context; nothing resident.
- **Credentials:** password used transiently, never persisted, redacted in
  logs/checkpoints (extend existing `redactPassword`).
- **At rest:** cookies encrypted (envelope/KMS), keyed per student, TTL = session
  lifetime, purged on expiry/logout.
- **Worker hardening:** ephemeral FS, no shared volumes, egress allow-list (LMS +
  SSO + Duo domains only).
- **MFA holds:** TTL-bounded; force-closed on expiry (no indefinite resident sessions).

---

## 7. LangGraph-first, honestly (rule #4)

- The **login reasoning** (page-state classification, MFA branching, bounded retries)
  is the existing **LoginGraph** — a genuine decomposition. Kept as-is.
- The **session/resource lifecycle** (acquire context → run graph → harvest →
  release, with the mfa-pending branch) is **deterministic infrastructure**, not
  reasoning. Modeling it as an LLM LangGraph would be cargo-cult. It is specified as
  an explicit, testable **state machine** in the SessionManager:

```
IDLE → ACQUIRING → RUNNING ─┬─ AUTHENTICATED → HARVEST → RELEASED
                            ├─ MFA_PENDING → HELD ─(confirm)→ RUNNING
                            │                     └(ttl)→ RELEASED(forced)
                            └─ ERROR → RELEASED
```
Every terminal transition releases the context. This respects "LangGraph-first for
non-trivial *work*" without spurious graphs over plumbing.

---

## 8. Operationalisation (rule #7)

- **Metrics:** logins {started, authenticated, mfa_pending, error}; classify-retry
  exhaustion count; context acquire latency; pool utilisation; queue depth; context
  leak count; held-MFA count.
- **Tracing:** per-session LoginGraph trace (exists) + lifecycle transitions.
- **Artifacts:** per-state screenshots (exists) to a bounded, GC'd store.
- **Health:** Pool `/health`; worker liveness; CDP reconnect.
- **GC:** TTL sweeps for leaked contexts + held MFA sessions (extend the registry GC).
- **Limits:** per-worker context cap; memory caps; worker recycle after R contexts.
- **Rollout:** feature-flagged (a LoginGraph flag already exists, `server.ts:32`).
  Canary a subset of students; instant fallback.
- **Runbook:** pool exhausted → backpressure; worker crash → context lost → student
  re-login (idempotent); SSO error → `login_error`; CDP drop → reconnect.

---

## 9. Migration plan (phased; each phase: hypothesis → one verification → sign-off)

- **Phase 0 — this spec sign-off.**
- **Phase 1 — Isolation primitive (highest value, lowest risk).** Replace
  default-context `newPage()` with `createBrowserContext()` + `ctx.close()` per
  login, behind the existing feature flag, on the current single OpenClaw worker.
  Fixes security + idempotency + the picker immediately, at current scale.
- **Phase 2 — Browser Pool service.** N workers × K contexts, autoscale, queue +
  backpressure. Reaches 10k concurrency.
- **Phase 3 — Isolated post-login scraping.** Migrate scraping to per-student
  contexts loaded from SessionStore; retire shared resident sessions; encrypt + TTL
  the store.

---

## 10. Acceptance tests (gated to the rules — written as hypotheses, run once)

- **A1 [#6,#1] Cross-tenant isolation:** login student A, then student B
  back-to-back. Assert B's context has **zero** A cookies and **no** account picker.
- **A2 [#1,#5] No picker on repeat:** login student A twice. Second login starts from
  an empty context → straight to the form, no "Pick an account".
- **A3 [#2] Concurrency:** M concurrent logins, each isolated; pool bounded; excess
  queued with backpressure (no failures, no shared state).
- **A4 [#7] Teardown:** after each login (success/error/TTL), assert the context is
  closed and pool `inUse` returns to baseline (no leak).
- **A5 [#6] Secrets:** no password in logs/checkpoints; stored cookies encrypted,
  keyed per student, purged on TTL.
- **A6 [#1] MFA resume:** mfa_pending → confirm resumes the same context to success;
  TTL expiry force-closes it.

---

## 11. Open questions for sign-off

- **Q1. [RESOLVED 2026-06-04 by probe]** Isolation unit = per-login
  `BrowserContext`. Probe against the live `chromium:9222` target (Chrome
  148, puppeteer-core 24) confirmed `createBrowserContext()` is supported, a
  cookie in ctxA is invisible in ctxB, and `close()` tears down cleanly. So we
  use ephemeral per-login **contexts** (K per worker), not per-login browsers.
  Remaining sub-question for §5 sizing: worker substrate for the *pool* (our own
  Chrome image vs `browserless/chrome`) — affects K, egress hardening, ops.
- **Q2.** SessionStore backing for encrypted cookies: harden `:PortalSession` in
  Falkor, or a dedicated secret store? Encryption key management (KMS vs app-level)?
- **Q3.** Peak concurrent-login estimate (cohort size × term-start window) to size N×K.
- **Q4.** Phase 1 scope: ship isolation on the single worker first (fast security
  win), or hold for the full pool? (Recommend ship Phase 1.)
- **Q5.** Does any existing post-login agent rely on the shared resident session in a
  way Phase 3 must preserve?

---

## 12. Explicitly rejected

- **Classifier "click the account picker" patch** — band-aid (#5); masks the
  isolation defect; leaves the cross-tenant security hole (#6) intact.
- **Clearing cookies between logins on a shared default context** — still shared,
  still racy under concurrency (#2/#6); not isolation.
```
