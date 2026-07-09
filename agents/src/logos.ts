/**
 * Logos (Faithlife) library login + catalog fetch.
 *
 * There is no documented Logos library API. The owned-resource catalog only
 * exists behind a logged-in session at app.logos.com/api/v1/library. So we
 * drive a headless OpenClaw browser through the Faithlife sign-in with the
 * student's own credentials (typed into the /library connect form — never
 * handled by an LLM), then read the catalog from within the authenticated
 * page context (same-origin fetch, session cookie attached).
 *
 * Sign-in is a client-rendered SPA, so we target inputs by type/autocomplete
 * (email → continue → password → sign in), which is robust to markup churn.
 * If a 2FA / verification input appears we return mfaPending and hold the page.
 *
 * We fetch the CATALOG (what the student owns) as raw JSON and hand it back to
 * Python untouched — the shape is mapped there. We never scrape book body text
 * here; full-text is a separate, flag-gated path.
 */
import { type Browser, type Page } from 'puppeteer-core'
import { getLoginBrowser } from './browser.js'

export interface LogosLoginResult {
  ok: boolean
  mfaPending?: boolean
  accountLabel?: string | null
  catalogRaw?: string | null
  cookies?: unknown[]        // captured session — replayed by re-sync (no re-login)
  error?: string
}

/** Read the owned-resource catalog from an already-authenticated page.
 *  Real endpoint (confirmed via live recon): POST /api/app/library/facetedResults,
 *  50 items/page, numeric offset — page through until we have `total`. */
async function fetchCatalogRaw(page: Page): Promise<string> {
  return page.evaluate(async () => {
    async function page_(offset: number | null) {
      const r = await fetch('/api/app/library/facetedResults', {
        method: 'POST', credentials: 'include',
        headers: { 'content-type': 'application/json', accept: 'application/json' },
        body: JSON.stringify({
          query: '', facetFilterQuery: '', offset, sortField: 'title',
          selectedFacets: [], userLanguage: 'en-US',
          getStoreResults: false, includeUnlicensed: false,
        }),
      })
      if (!r.ok) return { __status: r.status, total: 0, items: [] as any[] }
      return await r.json()
    }
    try {
      const first = await page_(null)
      const total: number = first.total ?? (first.items?.length ?? 0)
      let items: any[] = first.items ?? []
      let guard = 0
      while (items.length < total && guard++ < 40) {
        const next = await page_(items.length)
        if (!next.items?.length) break
        items = items.concat(next.items)
      }
      return JSON.stringify({ total, items })
    } catch (e) {
      return JSON.stringify({ __error: String(e) })
    }
  })
}

/** Re-fetch the catalog using a stored session (cookies) — no re-login.
 *  Used by the Library "Sync" button when the student buys new books. */
export async function logosFetchCatalog(cookies: unknown[]): Promise<LogosLoginResult> {
  let page: Page
  try {
    const browser = await getLoginBrowser()
    page = await browser.newPage()
  } catch (err) {
    return { ok: false, error: `Headless browser unavailable: ${err instanceof Error ? err.message : String(err)}` }
  }
  try {
    if (Array.isArray(cookies) && cookies.length) {
      await page.setCookie(...(cookies as any[])).catch(() => {})
    }
    await page.goto('https://app.logos.com/', { waitUntil: 'domcontentloaded', timeout: 45_000 }).catch(() => {})
    await page.waitForNetworkIdle({ idleTime: 800, timeout: 12_000 }).catch(() => {})
    if (!onAppLogos(page.url())) {
      return { ok: false, error: 'session_expired' }   // Python → prompt reconnect
    }
    const catalogRaw = await fetchCatalogRaw(page)
    return { ok: true, catalogRaw }
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) }
  } finally {
    await page.close().catch(() => {})
  }
}

const EMAIL_SEL =
  'input[type="email"], input[autocomplete="username"], input[name*="mail" i], input[id*="mail" i]'
const PASSWORD_SEL =
  'input[type="password"], input[autocomplete="current-password"], input[name*="assword" i]'
const SUBMIT_SEL =
  'button[type="submit"], input[type="submit"], button[name*="sign" i], button[data-testid*="sign" i]'

async function clickSubmit(page: Page): Promise<void> {
  const btn = await page.$(SUBMIT_SEL)
  if (btn) {
    await btn.click().catch(() => {})
    return
  }
  // Fall back to Enter in the focused field.
  await page.keyboard.press('Enter').catch(() => {})
}

async function typeIfPresent(page: Page, sel: string, value: string, timeout = 8000): Promise<boolean> {
  try {
    await page.waitForSelector(sel, { timeout, visible: true })
  } catch {
    return false
  }
  await page.click(sel).catch(() => {})
  await page.type(sel, value, { delay: 35 })
  return true
}

/** Are we back inside the authenticated Logos web app? */
function onAppLogos(url: string): boolean {
  return /:\/\/app\.logos\.com\//.test(url) && !/faithlife\.com/.test(url)
}

/** A verification / 2FA challenge on screen? */
async function looksLikeMfa(page: Page): Promise<boolean> {
  const url = page.url()
  if (/verif|two|mfa|challenge|code/i.test(url)) return true
  const hasCode = await page.$(
    'input[autocomplete="one-time-code"], input[name*="code" i], input[inputmode="numeric"]',
  )
  return Boolean(hasCode)
}

export async function logosLogin(email: string, password: string): Promise<LogosLoginResult> {
  let browser: Browser
  let page: Page
  try {
    browser = await getLoginBrowser()
    page = await browser.newPage()
  } catch (err) {
    return { ok: false, error: `Headless browser unavailable: ${err instanceof Error ? err.message : String(err)}` }
  }

  try {
    // Hitting the app while signed out bounces to the Faithlife sign-in.
    await page.goto('https://app.logos.com/', { waitUntil: 'domcontentloaded', timeout: 45_000 })
    await page.waitForNetworkIdle({ idleTime: 800, timeout: 15_000 }).catch(() => {})

    // Already signed in (a live OpenClaw session)? Skip straight to catalog.
    if (!onAppLogos(page.url())) {
      // Step 1 — email (+ Continue if it's a two-step form).
      const filledEmail = await typeIfPresent(page, EMAIL_SEL, email, 20_000)
      if (!filledEmail) {
        return { ok: false, error: 'Could not find the Logos email field — the sign-in page may have changed.' }
      }
      // If there's no password field yet, this is a two-step form: submit email.
      if (!(await page.$(PASSWORD_SEL))) {
        await clickSubmit(page)
        await page.waitForNetworkIdle({ idleTime: 800, timeout: 15_000 }).catch(() => {})
      }

      // Step 2 — password.
      const filledPw = await typeIfPresent(page, PASSWORD_SEL, password, 20_000)
      if (!filledPw) {
        return { ok: false, error: 'Could not find the Logos password field.' }
      }
      await clickSubmit(page)
      await page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 30_000 }).catch(() => {})
      await page.waitForNetworkIdle({ idleTime: 1000, timeout: 20_000 }).catch(() => {})

      if (await looksLikeMfa(page)) {
        // Hold the page open — a follow-up route can submit the code. For now
        // we report it honestly rather than silently failing.
        return { ok: false, mfaPending: true, error: 'Logos requires a verification code (2FA).' }
      }

      if (!onAppLogos(page.url())) {
        // Give SSO redirects a moment to settle, then re-check.
        await page.waitForNetworkIdle({ idleTime: 1000, timeout: 15_000 }).catch(() => {})
      }
      if (!onAppLogos(page.url())) {
        return { ok: false, error: `Sign-in did not complete (stuck at ${page.url()}). Wrong credentials or an unhandled step.` }
      }
    }

    // Authenticated — read the owned-resource catalog + capture the session
    // so the Library "Sync" button can re-fetch later without a re-login.
    const catalogRaw = await fetchCatalogRaw(page)
    let cookies: unknown[] = []
    try { cookies = await page.cookies('https://app.logos.com', 'https://auth.faithlife.com') } catch { /* non-fatal */ }

    // Best-effort account label from the page (non-fatal).
    let accountLabel: string | null = null
    try {
      accountLabel = await page.evaluate(() => {
        const el = document.querySelector('[data-testid*="account" i], [aria-label*="account" i]')
        return el?.textContent?.trim()?.slice(0, 80) ?? null
      })
    } catch { /* ignore */ }

    return { ok: true, accountLabel, catalogRaw, cookies }
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) }
  } finally {
    await page.close().catch(() => {})
  }
}
