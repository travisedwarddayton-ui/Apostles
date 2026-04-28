/**
 * Express routes for the agent service.
 * POST /invoke              — run agent with message
 * POST /session/login       — browser-based SSO login (Microsoft Entra ID, Shibboleth, generic)
 * POST /session/confirm     — post-MFA portal cookie capture
 * POST /session             — direct cookie capture (used by session_capture tool)
 * GET  /session             — check session status
 * GET  /history             — conversation history
 * GET  /health              — liveness check
 */

import { Router, type Request, type Response } from 'express'
import { type Page } from 'puppeteer-core'
import { invoke } from './orchestrator.js'
import { getNeo4jDriver } from './tools/neo4j.js'
import { getLoginBrowser } from './browser.js'
import { getUniversityPortals, type PortalDef } from './university-portals.js'

/**
 * Pages waiting for the student to approve MFA.
 * Keyed by student_email — held open in the headless browser until /session/confirm is called.
 */
const mfaPendingPages = new Map<string, Page>()

export const router = Router()

async function runNeo4j(cypher: string, params: Record<string, unknown> = {}) {
  const driver = getNeo4jDriver()
  const s = driver.session()
  try { return await s.run(cypher, params) }
  finally { await s.close() }
}

// ---------------------------------------------------------------------------
// Login helper types + functions
// ---------------------------------------------------------------------------

type LoginProvider = 'microsoft_entra' | 'shibboleth' | 'generic'

type PageState =
  | { type: 'mfa_duo';          url: string; message: string }
  | { type: 'mfa_authenticator'; url: string; message: string }
  | { type: 'kmsi';             url: string }
  | { type: 'login_error';      url: string; message: string }
  | { type: 'login_form';       url: string }
  | { type: 'authenticated';    url: string }

interface CookieData {
  name: string
  value: string
  domain: string
  path: string
  expires: string
  httpOnly: boolean
  secure: boolean
  sameSite?: string
}

function detectLoginProvider(url: string, title: string): LoginProvider {
  if (url.includes('login.microsoftonline.com') || url.includes('login.windows.net')) {
    return 'microsoft_entra'
  }
  if (url.includes('/idp/') || url.includes('shibboleth') || title.toLowerCase().includes('shibboleth')) {
    return 'shibboleth'
  }
  return 'generic'
}

async function getPageState(page: Page): Promise<PageState> {
  const url = page.url()
  const title = (await page.title()).toLowerCase()
  const bodyText = await page.evaluate(() =>
    (document.body?.textContent ?? '').toLowerCase().slice(0, 3000),
  )

  // Duo Security — old-style redirect or embedded frame detection
  if (url.includes('duosecurity.com') || url.includes('duofed') || title.includes('duo security')) {
    return { type: 'mfa_duo', url, message: 'Duo Security MFA required — approve the push notification in your Duo app.' }
  }

  // Still on Microsoft Entra ID
  if (url.includes('login.microsoftonline.com') || url.includes('login.windows.net')) {
    if (
      bodyText.includes('approve sign-in request') ||
      bodyText.includes('check your phone') ||
      bodyText.includes('approve a request') ||
      bodyText.includes('verify your identity') ||
      bodyText.includes('number matching') ||
      (title.includes('sign in') && bodyText.includes('authenticator'))
    ) {
      return { type: 'mfa_authenticator', url, message: 'Microsoft Authenticator MFA required — approve the sign-in request in your authenticator app.' }
    }
    if (bodyText.includes('stay signed in') || bodyText.includes("don't show this again")) {
      return { type: 'kmsi', url }
    }
    if (
      bodyText.includes('incorrect username or password') ||
      bodyText.includes("that microsoft account doesn't exist") ||
      bodyText.includes('your account or password is incorrect') ||
      bodyText.includes("we couldn't find an account")
    ) {
      return { type: 'login_error', url, message: 'Invalid credentials. Please check your username and password.' }
    }
    // We're still on a login form page
    return { type: 'login_form', url }
  }

  // Shibboleth or other IdP error messages
  if (bodyText.includes('invalid credentials') || bodyText.includes('incorrect username or password') || bodyText.includes('login failed')) {
    return { type: 'login_error', url, message: 'Invalid credentials. Please check your username and password.' }
  }

  return { type: 'authenticated', url }
}

/**
 * Microsoft Entra ID (Azure AD) login flow.
 * Fills the email field, clicks Next, fills the password, clicks Sign In.
 * Leaves the page in whatever state results (MFA, KMSI, or authenticated).
 */
async function performMicrosoftLogin(page: Page, username: string, password: string): Promise<void> {
  // Wait for the email/username field
  await page.waitForSelector('input[name="loginfmt"], #i0116', { timeout: 12000 })

  // Clear any pre-filled value and type the username
  await page.evaluate(() => {
    const el = document.querySelector<HTMLInputElement>('input[name="loginfmt"], #i0116')
    if (el) el.value = ''
  })
  await page.focus('input[name="loginfmt"], #i0116')
  await page.type('input[name="loginfmt"], #i0116', username, { delay: 40 })

  // Click Next
  await page.click('#idSIButton9')
  await new Promise(r => setTimeout(r, 2000))

  // Wait for either a password field or a username error
  await Promise.race([
    page.waitForSelector('input[name="passwd"], #i0118', { timeout: 8000 }).catch(() => null),
    page.waitForSelector('#usernameError, .alert-error', { timeout: 8000 }).catch(() => null),
    new Promise(r => setTimeout(r, 5000)),
  ])

  // Surface username errors immediately
  const usernameError = await page.$('#usernameError, .alert-error')
  if (usernameError) {
    const msg = await page.evaluate(el => (el as HTMLElement)?.innerText?.trim() ?? '', usernameError)
    throw new Error(msg || "That account doesn't exist or the username is incorrect.")
  }

  const passwordField = await page.$('input[name="passwd"], #i0118')
  if (!passwordField) {
    throw new Error('Password field did not appear after username entry — the login page may have changed.')
  }

  await passwordField.type(password, { delay: 40 })

  // Click Sign In
  await page.click('#idSIButton9')

  // Wait for navigation away from the password page
  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, 5000)),
  ])
  // Extra settle time — Duo or MS Authenticator prompts render after a short delay
  await new Promise(r => setTimeout(r, 3000))
}

/**
 * Shibboleth IdP login flow.
 */
async function performShibbolethLogin(page: Page, username: string, password: string): Promise<void> {
  await page.waitForSelector('input[name="j_username"], #username, input[type="text"]', { timeout: 10000 })

  const usernameField = await page.$('input[name="j_username"], #username')
  const passwordField = await page.$('input[name="j_password"], #password, input[type="password"]')
  if (!usernameField || !passwordField) {
    throw new Error('Shibboleth login fields not found on the page.')
  }

  await usernameField.type(username, { delay: 40 })
  await passwordField.type(password, { delay: 40 })
  await page.keyboard.press('Enter')

  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, 5000)),
  ])
  await new Promise(r => setTimeout(r, 2000))
}

function formatCookies(cookies: Array<{
  name: string; value: string; domain: string; path: string
  expires: number; httpOnly: boolean; secure: boolean; sameSite?: string
}>): CookieData[] {
  return cookies.map(c => ({
    name: c.name,
    value: c.value,
    domain: c.domain,
    path: c.path,
    expires: c.expires !== -1 ? new Date(c.expires * 1000).toISOString() : 'session',
    httpOnly: c.httpOnly,
    secure: c.secure,
    sameSite: c.sameSite,
  }))
}

/**
 * Navigate to each portal on the given page and persist cookies to Neo4j.
 * Relies on an established SSO session (Microsoft Entra ID or Shibboleth) in the browser.
 * Returns the number of portals successfully captured.
 */
async function captureAndPersistPortals(
  page: Page,
  portals: PortalDef[],
  studentEmail: string,
): Promise<number> {
  const now = new Date()
  const defaultExpiry = new Date(now.getTime() + 8 * 60 * 60 * 1000)
  let captured = 0

  for (const portal of portals) {
    try {
      await page.goto(portal.url, { waitUntil: 'domcontentloaded', timeout: 30000 })
      await new Promise(r => setTimeout(r, 3000))

      // Handle KMSI (Stay signed in?) if it appears after SSO
      const state = await getPageState(page)
      if (state.type === 'kmsi') {
        await page.click('#idSIButton9').catch(() => {})
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 3000)),
        ])
      }

      const finalState = await getPageState(page)

      // If we're still on an auth/login page, SSO didn't take — skip this portal
      if (
        finalState.type === 'login_form' ||
        finalState.type === 'mfa_duo' ||
        finalState.type === 'mfa_authenticator'
      ) {
        console.warn(`[session] SSO not yet established for ${portal.name} (${page.url()}) — skipping`)
        continue
      }

      const rawCookies = await page.cookies() as Array<{
        name: string; value: string; domain: string; path: string
        expires: number; httpOnly: boolean; secure: boolean; sameSite?: string
      }>
      if (!rawCookies.length) continue

      const cookies = formatCookies(rawCookies)

      // Determine earliest real expiry
      let earliest = defaultExpiry
      for (const c of cookies) {
        if (c.expires && c.expires !== 'session') {
          const exp = new Date(c.expires)
          if (exp > now && exp < earliest) earliest = exp
        }
      }

      await runNeo4j(
        `MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
         SET ps.portal_url = $portal_url, ps.cookies_json = $cj, ps.token_type = 'cookie',
             ps.portal_name = $name, ps.captured_at = $now, ps.expires_at = $exp,
             ps.last_validated_at = $now, ps.status = 'active'`,
        {
          email: studentEmail,
          domain: portal.domain,
          portal_url: page.url(),
          cj: JSON.stringify(cookies),
          name: portal.name,
          now: now.toISOString(),
          exp: earliest.toISOString(),
        },
      )

      captured++
      console.log(`[session] captured ${portal.name} for ${studentEmail} (${cookies.length} cookies, expires ${earliest.toISOString()})`)
    } catch (err) {
      console.warn(`[session] failed to capture ${portal.name}:`, err instanceof Error ? err.message : err)
    }
  }

  return captured
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

router.get('/health', (_req: Request, res: Response) => {
  res.json({ status: 'ok', service: 'dio-agents', phase: 1 })
})

/**
 * POST /session/login
 *
 * Drives a headless Chromium browser through the university portal's SSO login.
 * Supports: Microsoft Entra ID (NYU Brightspace + Albert), Shibboleth, and generic forms.
 *
 * Body fields:
 *   university_domain, portal_url, username, password  — required
 *   wait_for_mfa: true  — optional; if set, blocks (up to 3 min) waiting for MFA approval
 *                         instead of returning mfa_pending immediately.  Use this for
 *                         background login flows where no interactive UI is available.
 *
 * Possible responses:
 *   { success: true, portals_captured: N }              — logged in, cookies stored
 *   { success: false, mfa_pending: true, status: 'mfa_pending' } — awaiting MFA (interactive)
 *   { success: false, mfa_timeout: true }               — MFA not approved within timeout
 *   { success: false, error: '...' }                    — bad credentials or form not found
 */
router.post('/session/login', async (req: Request, res: Response) => {
  const { university_domain, portal_url, username, password, wait_for_mfa } = req.body
  if (!university_domain || !portal_url || !username || !password) {
    res.status(400).json({ error: 'university_domain, portal_url, username, and password are required' })
    return
  }

  const fullUsername = username.includes('@') ? username : `${username}@${university_domain}`
  const studentEmail = fullUsername

  let page: Page | null = null
  try {
    const browser = await getLoginBrowser()
    page = await browser.newPage()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/login] browser launch failed:', msg)
    res.status(503).json({ success: false, error: 'Headless browser unavailable — check container setup.' })
    return
  }

  try {
    // Navigate to portal — will redirect to SSO provider
    await page.goto(portal_url, { waitUntil: 'domcontentloaded', timeout: 30000 })
    await new Promise(r => setTimeout(r, 2000))

    const currentUrl = page.url()
    const title = await page.title()
    const loginProvider = detectLoginProvider(currentUrl, title)
    console.log(`[session/login] ${studentEmail} → ${loginProvider} (${currentUrl})`)

    switch (loginProvider) {
      case 'microsoft_entra':
        await performMicrosoftLogin(page, fullUsername, password)
        break

      case 'shibboleth':
        await performShibbolethLogin(page, fullUsername, password)
        break

      default: {
        const usernameField = await page.$('input[type="email"], input[type="text"], input[name="username"]')
        const passwordField = await page.$('input[type="password"]')
        if (!usernameField || !passwordField) {
          await page.close().catch(() => {})
          res.status(422).json({ success: false, error: 'Could not find a login form on the portal page.' })
          return
        }
        await usernameField.type(fullUsername, { delay: 40 })
        await passwordField.type(password, { delay: 40 })
        await page.keyboard.press('Enter')
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 5000)),
        ])
        await new Promise(r => setTimeout(r, 2000))
      }
    }

    // Evaluate post-submit state
    let state = await getPageState(page)

    if (state.type === 'login_error') {
      await page.close().catch(() => {})
      res.json({ success: false, error: state.message })
      return
    }

    if (state.type === 'mfa_duo' || state.type === 'mfa_authenticator') {
      if (wait_for_mfa) {
        // Background login: poll for up to 3 minutes while student approves on phone.
        // Microsoft Authenticator sends a push notification — no browser UI needed.
        console.log(`[session/login] MFA pending for ${studentEmail}, waiting up to 3 min...`)
        const deadline = Date.now() + 180_000
        let resolved = false

        while (Date.now() < deadline) {
          await new Promise(r => setTimeout(r, 6000))
          state = await getPageState(page)
          if (state.type === 'kmsi' || state.type === 'authenticated') { resolved = true; break }
          if (state.type === 'login_error') {
            await page.close().catch(() => {})
            res.json({ success: false, error: (state as { message: string }).message })
            return
          }
        }

        if (!resolved) {
          await page.close().catch(() => {})
          res.json({ success: false, mfa_timeout: true, error: 'MFA was not approved within 3 minutes.' })
          return
        }
      } else {
        // Interactive login: store page so /session/confirm can pick it up after student approves.
        // Clean up any previous pending page for this student first.
        const prev = mfaPendingPages.get(studentEmail)
        if (prev && !prev.isClosed()) await prev.close().catch(() => {})
        mfaPendingPages.set(studentEmail, page)

        res.json({
          success: false,
          mfa_pending: true,
          status: 'mfa_pending',
          university_domain,
          student_email: studentEmail,
          message: (state as { message: string }).message,
        })
        return
      }
    }

    // KMSI ("Stay signed in?") — click Yes
    if (state.type === 'kmsi') {
      await page.click('#idSIButton9').catch(() => {})
      await Promise.race([
        page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
        new Promise(r => setTimeout(r, 3000)),
      ])
    }

    // Capture cookies for all university portals via SSO chain
    const portals = getUniversityPortals(university_domain)
    const captured = await captureAndPersistPortals(page, portals, studentEmail)

    await runNeo4j(
      `MERGE (st:Student {email: $email}) SET st.university_domain = $domain, st.portal_url = $portal_url, st.updated_at = $now`,
      { email: studentEmail, domain: university_domain, portal_url, now: new Date().toISOString() },
    )

    await page.close().catch(() => {})
    console.log(`[session/login] success — ${studentEmail}, ${captured} portals captured`)
    res.json({ success: true, student_email: studentEmail, portals_captured: captured, ttl_minutes: 480 })

  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/login] error:', msg)
    await page?.close().catch(() => {})
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session/confirm
 *
 * Called after the student approves MFA.  Checks the stored headless browser page
 * for this student (placed there by /session/login on mfa_pending), confirms the
 * MFA has been approved, captures portal cookies, and stores them in Neo4j.
 *
 * Falls back to trying SSO on a fresh page if no pending page is tracked
 * (covers the legacy OpenClaw / external browser case).
 *
 * Possible responses:
 *   { success: true, portals_captured: N }
 *   { success: false, mfa_still_pending: true }   — MFA not yet approved
 */
router.post('/session/confirm', async (req: Request, res: Response) => {
  const { university_domain, student_email } = req.body
  if (!university_domain || !student_email) {
    res.status(400).json({ error: 'university_domain and student_email are required' })
    return
  }

  try {
    const portals = getUniversityPortals(university_domain)

    // -----------------------------------------------------------------------
    // Primary: use the headless page stored on mfa_pending
    // -----------------------------------------------------------------------
    const pendingPage = mfaPendingPages.get(student_email)
    if (pendingPage && !pendingPage.isClosed()) {
      const state = await getPageState(pendingPage)

      if (state.type === 'mfa_duo' || state.type === 'mfa_authenticator') {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'MFA has not been approved yet — please approve the request in your authenticator then try again.',
        })
        return
      }

      // Handle KMSI if it appeared after MFA approval
      if (state.type === 'kmsi') {
        await pendingPage.click('#idSIButton9').catch(() => {})
        await Promise.race([
          pendingPage.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 3000)),
        ])
      }

      const captured = await captureAndPersistPortals(pendingPage, portals, student_email)
      mfaPendingPages.delete(student_email)
      await pendingPage.close().catch(() => {})

      if (captured === 0) {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'MFA approved but could not reach any portals yet — please try again in a moment.',
        })
        return
      }

      await runNeo4j(
        `MERGE (st:Student {email: $email}) SET st.university_domain = $domain, st.updated_at = $now`,
        { email: student_email, domain: university_domain, now: new Date().toISOString() },
      )

      console.log(`[session/confirm] success (headless) — ${student_email}, ${captured} portals captured`)
      res.json({ success: true, student_email, portals_captured: captured, ttl_minutes: 480 })
      return
    }

    // -----------------------------------------------------------------------
    // Fallback: open a fresh headless page and try SSO without credentials.
    // Works when an Azure AD / Shibboleth SSO session already exists in the
    // login browser (e.g. after a previous successful authenticate).
    // -----------------------------------------------------------------------
    const browser = await getLoginBrowser()
    const page = await browser.newPage()
    try {
      const captured = await captureAndPersistPortals(page, portals, student_email)

      if (captured === 0) {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'Could not access any portals — MFA may not have completed yet. Please try again.',
        })
        return
      }

      await runNeo4j(
        `MERGE (st:Student {email: $email}) SET st.university_domain = $domain, st.updated_at = $now`,
        { email: student_email, domain: university_domain, now: new Date().toISOString() },
      )

      console.log(`[session/confirm] success (SSO fallback) — ${student_email}, ${captured} portals captured`)
      res.json({ success: true, student_email, portals_captured: captured, ttl_minutes: 480 })
    } finally {
      await page.close().catch(() => {})
    }

  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/confirm] error:', msg)
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session
 * Frontend/tool sends cookies after student completes portal login externally.
 */
router.post('/session', async (req: Request, res: Response) => {
  const { student_email, university_domain, cookies, portal_url } = req.body
  if (!student_email || !university_domain || !cookies) {
    res.status(400).json({ error: 'student_email, university_domain, and cookies are required' })
    return
  }

  try {
    const now = new Date()
    const defaultExpiry = new Date(now.getTime() + 8 * 60 * 60 * 1000)
    let earliest = defaultExpiry
    for (const c of cookies) {
      if (c.expires && c.expires !== 'session') {
        const exp = new Date(c.expires)
        if (exp < earliest && exp > now) earliest = exp
      }
    }

    await runNeo4j(
      `MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
       SET ps.portal_url = $portal_url, ps.cookies_json = $cj, ps.token_type = 'cookie',
           ps.captured_at = $now, ps.expires_at = $exp, ps.last_validated_at = $now, ps.status = 'active'`,
      { email: student_email, domain: university_domain, portal_url: portal_url || null, cj: JSON.stringify(cookies), now: now.toISOString(), exp: earliest.toISOString() },
    )

    await runNeo4j(
      `MERGE (st:Student {email: $email}) SET st.university_domain = $domain, st.portal_url = $portal_url, st.updated_at = $now`,
      { email: student_email, domain: university_domain, portal_url: portal_url || null, now: now.toISOString() },
    )

    res.json({ captured: true, cookie_count: cookies.length, expires_at: earliest.toISOString(), ttl_minutes: Math.round((earliest.getTime() - now.getTime()) / 60000) })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session] capture error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /session?student_email=<email>&university_domain=<domain>
 */
router.get('/session', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  const domain = req.query.university_domain as string
  if (!email) { res.status(400).json({ error: 'student_email is required' }); return }

  try {
    const where = domain
      ? 'ps.student_email = $email AND ps.university_domain = $domain'
      : 'ps.student_email = $email'
    const result = await runNeo4j(
      `MATCH (ps:PortalSession) WHERE ${where} RETURN ps LIMIT 1`,
      domain ? { email, domain } : { email },
    )
    const rec = result.records[0]?.get('ps')?.properties ?? null

    if (!rec) { res.json({ status: 'none', message: 'No portal session. Student needs to log in.' }); return }

    if (rec.status === 'invalid') {
      res.json({ status: 'invalid', reason: rec.invalidation_reason || 'Session was invalidated', invalidated_at: rec.invalidated_at })
      return
    }

    const now = new Date()
    const expiresAt = rec.expires_at ? new Date(rec.expires_at) : null
    if (expiresAt && expiresAt <= now) {
      await runNeo4j(`MATCH (ps:PortalSession {student_email: $e}) SET ps.status = 'expired'`, { e: email })
      res.json({ status: 'expired', expired_at: rec.expires_at, message: 'Session expired. Student needs to re-login.' })
      return
    }

    const cookies = rec.cookies_json ? JSON.parse(rec.cookies_json) : []
    res.json({
      status: 'active', university_domain: rec.university_domain, portal_url: rec.portal_url,
      portal_name: rec.portal_name || null,
      cookie_count: cookies.length,
      ttl_minutes: expiresAt ? Math.round((expiresAt.getTime() - now.getTime()) / 60000) : null,
      captured_at: rec.captured_at, expires_at: rec.expires_at,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})

/**
 * POST /invoke
 */
router.post('/invoke', async (req: Request, res: Response) => {
  const { message, student_email, conversation_id, agent } = req.body
  if (!message || !student_email) {
    res.status(400).json({ error: 'message and student_email are required' })
    return
  }

  try {
    const convId = conversation_id || null
    const now = new Date().toISOString()

    await runNeo4j(
      `MERGE (st:Student {email: $email})
       CREATE (cm:ConversationMessage {
         student_email: $email, conversation_id: $conv_id,
         role: 'user', content: $content, timestamp: $now
       })
       CREATE (st)-[:HAS_CONVERSATION]->(cm)`,
      { email: student_email, conv_id: convId, content: message, now },
    )

    const result = await invoke({ message, student_email, conversation_id, agent })

    await runNeo4j(
      `MERGE (st:Student {email: $email})
       CREATE (cm:ConversationMessage {
         student_email: $email, conversation_id: $conv_id,
         role: 'assistant', content: $content, agent: $agent,
         tokens: $tokens, timestamp: $now
       })
       CREATE (st)-[:HAS_CONVERSATION]->(cm)`,
      { email: student_email, conv_id: convId, content: result.response, agent: result.agent || null, tokens: result.tokens || null, now: new Date().toISOString() },
    )

    res.json(result)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[invoke] error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /history?student_email=<email>&limit=<n>
 */
router.get('/history', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  if (!email) { res.status(400).json({ error: 'student_email is required' }); return }
  const limit = parseInt(req.query.limit as string) || 50

  try {
    const result = await runNeo4j(
      `MATCH (cm:ConversationMessage {student_email: $email})
       RETURN cm ORDER BY cm.timestamp DESC LIMIT $limit`,
      { email, limit },
    )
    const history = result.records.map((r: any) => r.get('cm').properties).reverse()
    res.json(history)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})
