/**
 * Per-session Page handle registry — design §6.1.
 *
 * Page objects are not serialisable into LangGraph state, so they live here
 * keyed by sessionId. The graph carries only the sessionId.
 *
 * A periodic GC sweeps entries older than TTL so abandoned MFA flows don't
 * leak browser sessions.
 */
import type { Page, Browser } from 'puppeteer-core'
import { BUDGETS } from './state.js'
import { closeIsolated } from '../browser.js'

interface Entry {
  page: Page
  browser: Browser
  createdAt: number
  lastTouched: number
}

const sessions = new Map<string, Entry>()
let gcTimer: NodeJS.Timeout | null = null

export function adoptPage(sessionId: string, page: Page, browser: Browser): void {
  const now = Date.now()
  sessions.set(sessionId, { page, browser, createdAt: now, lastTouched: now })
  ensureGcStarted()
}

export function getPage(sessionId: string): Page | undefined {
  const e = sessions.get(sessionId)
  if (!e) return undefined
  if (e.page.isClosed()) {
    sessions.delete(sessionId)
    return undefined
  }
  e.lastTouched = Date.now()
  return e.page
}

export function getBrowser(sessionId: string): Browser | undefined {
  const e = sessions.get(sessionId)
  return e?.browser
}

export async function closeSession(sessionId: string): Promise<void> {
  const e = sessions.get(sessionId)
  sessions.delete(sessionId)
  if (!e) return
  // Close the login's ISOLATED context (destroys its cookie jar), not just the
  // page — the security/idempotency guarantee. The shared browser is untouched.
  await closeIsolated(e.page)
}

export function sessionCount(): number {
  return sessions.size
}

function ensureGcStarted(): void {
  if (gcTimer) return
  gcTimer = setInterval(() => {
    const cutoff = Date.now() - BUDGETS.PAGE_HANDLE_TTL_MS
    for (const [sid, e] of sessions) {
      if (e.lastTouched < cutoff || e.page.isClosed()) {
        sessions.delete(sid)
        // TTL backstop: force-close the isolated context of an abandoned MFA
        // flow so no resident session leaks (no indefinite held contexts).
        closeIsolated(e.page).catch(() => {})
      }
    }
  }, BUDGETS.PAGE_HANDLE_GC_INTERVAL_MS)
  // Don't block Node process exit on the GC timer.
  gcTimer.unref?.()
}

export function stopGc(): void {
  if (gcTimer) {
    clearInterval(gcTimer)
    gcTimer = null
  }
}
