/**
 * Express routes for the agent service.
 * POST /invoke       — run agent with message
 * POST /session      — capture portal cookies after student login
 * GET  /session      — check session status
 * GET  /health       — liveness check
 */

import { Router, type Request, type Response } from 'express'
import { invoke } from './orchestrator.js'
import { getMongoDb } from './tools/mongo.js'

export const router = Router()

router.get('/health', (_req: Request, res: Response) => {
  res.json({ status: 'ok', service: 'dio-agents', phase: 1 })
})

// ---------------------------------------------------------------------------
// Session management — portal cookie lifecycle
// ---------------------------------------------------------------------------

/**
 * POST /session/login
 * Called by FastAPI portal login endpoint.
 * Uses headless browser to log into the university portal, captures cookies.
 *
 * Body: { university_domain, portal_url, username, password }
 * Returns: { success, cookie_count, ttl_minutes, error? }
 */
router.post('/session/login', async (req: Request, res: Response) => {
  const { university_domain, portal_url, username, password } = req.body

  if (!university_domain || !portal_url || !username || !password) {
    res.status(400).json({ error: 'university_domain, portal_url, username, and password are required' })
    return
  }

  try {
    // TODO: When OpenClaw is wired, this does:
    // 1. browser_navigate(portal_url)
    // 2. browser_extract("find the login form")
    // 3. browser_fill(username + password fields)
    // 4. browser_click("submit / sign in")
    // 5. Wait for redirect to authenticated portal
    // 6. Extract all cookies from browser context
    // 7. Store via session_capture

    // For now: stub that simulates successful login + creates a session
    const db = await getMongoDb()
    const now = new Date()
    const DEFAULT_SESSION_HOURS = 8
    const expiresAt = new Date(now.getTime() + DEFAULT_SESSION_HOURS * 60 * 60 * 1000)
    const studentEmail = `${username}@${university_domain}`

    // Create placeholder session (real implementation gets cookies from browser)
    const stubCookies = [
      { name: 'JSESSIONID', value: `stub_${Date.now()}`, domain: `.${university_domain}`, path: '/', expires: expiresAt.toISOString(), httpOnly: true, secure: true },
      { name: 'portal_auth', value: `stub_${Date.now()}`, domain: `.${university_domain}`, path: '/', expires: 'session', httpOnly: false, secure: true },
    ]

    await db.collection('portal_sessions').updateOne(
      { student_email: studentEmail, university_domain },
      {
        $set: {
          student_email: studentEmail,
          university_domain,
          portal_url,
          cookies: stubCookies,
          captured_at: now,
          expires_at: expiresAt,
          last_validated_at: now,
          status: 'active',
        },
      },
      { upsert: true },
    )

    const ttlMinutes = Math.round((expiresAt.getTime() - now.getTime()) / 60000)

    console.log(`[session/login] session created for ${studentEmail} @ ${university_domain} (TTL: ${ttlMinutes}min)`)

    res.json({
      success: true,
      cookie_count: stubCookies.length,
      ttl_minutes: ttlMinutes,
      student_email: studentEmail,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/login] error:', msg)
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session
 * Called by the frontend after the student completes portal login.
 * The browser captures cookies from the portal domain and sends them here.
 *
 * Body: { student_email, university_domain, portal_url, cookies: [{name, value, domain, path, expires, httpOnly, secure}] }
 */
router.post('/session', async (req: Request, res: Response) => {
  const { student_email, university_domain, portal_url, cookies } = req.body

  if (!student_email || !university_domain || !cookies) {
    res.status(400).json({ error: 'student_email, university_domain, and cookies are required' })
    return
  }

  try {
    const db = await getMongoDb()
    const now = new Date()
    const DEFAULT_SESSION_HOURS = 8
    const defaultExpiry = new Date(now.getTime() + DEFAULT_SESSION_HOURS * 60 * 60 * 1000)

    // Find earliest cookie expiry
    let earliestExpiry = defaultExpiry
    for (const cookie of cookies) {
      if (cookie.expires && cookie.expires !== 'session') {
        const exp = new Date(cookie.expires)
        if (exp < earliestExpiry && exp > now) {
          earliestExpiry = exp
        }
      }
    }

    await db.collection('portal_sessions').updateOne(
      { student_email, university_domain },
      {
        $set: {
          student_email,
          university_domain,
          portal_url: portal_url || null,
          cookies,
          captured_at: now,
          expires_at: earliestExpiry,
          last_validated_at: now,
          status: 'active',
        },
      },
      { upsert: true },
    )

    // Also store/update the portal URL in student_profiles
    await db.collection('student_profiles').updateOne(
      { email: student_email },
      {
        $set: {
          email: student_email,
          university_domain,
          portal_url: portal_url || null,
          updated_at: now,
        },
      },
      { upsert: true },
    )

    const ttlMinutes = Math.round((earliestExpiry.getTime() - now.getTime()) / 60000)

    res.json({
      captured: true,
      cookie_count: cookies.length,
      expires_at: earliestExpiry.toISOString(),
      ttl_minutes: ttlMinutes,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session] capture error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /session?student_email=<email>&university_domain=<domain>
 * Check session status — active, expired, invalid, or none.
 */
router.get('/session', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  const domain = req.query.university_domain as string

  if (!email) {
    res.status(400).json({ error: 'student_email is required' })
    return
  }

  try {
    const db = await getMongoDb()
    const query: Record<string, string> = { student_email: email }
    if (domain) query.university_domain = domain

    const session = await db.collection('portal_sessions').findOne(query)

    if (!session) {
      res.json({ status: 'none', message: 'No portal session. Student needs to log in.' })
      return
    }

    const now = new Date()
    const expiresAt = new Date(session.expires_at)

    if (session.status === 'invalid') {
      res.json({
        status: 'invalid',
        reason: session.invalidation_reason || 'Session was invalidated',
        invalidated_at: session.invalidated_at,
      })
      return
    }

    if (expiresAt <= now) {
      // Auto-expire
      await db.collection('portal_sessions').updateOne(
        { _id: session._id },
        { $set: { status: 'expired' } },
      )
      res.json({
        status: 'expired',
        expired_at: session.expires_at,
        message: 'Session expired. Student needs to re-login.',
      })
      return
    }

    res.json({
      status: 'active',
      university_domain: session.university_domain,
      portal_url: session.portal_url,
      cookie_count: session.cookies.length,
      ttl_minutes: Math.round((expiresAt.getTime() - now.getTime()) / 60000),
      captured_at: session.captured_at,
      expires_at: session.expires_at,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})

/**
 * POST /invoke
 * Body: { message, student_email, conversation_id?, agent? }
 * Returns: { response, agent, tokens? }
 */
router.post('/invoke', async (req: Request, res: Response) => {
  const { message, student_email, conversation_id, agent } = req.body

  if (!message || !student_email) {
    res.status(400).json({ error: 'message and student_email are required' })
    return
  }

  try {
    // Save user message to conversation history
    const db = await getMongoDb()
    await db.collection('conversation_history').insertOne({
      student_email,
      conversation_id: conversation_id || null,
      role: 'user',
      content: message,
      timestamp: new Date(),
    })

    // Run agent (default: assistant, can specify email_agent, etc.)
    const result = await invoke({ message, student_email, conversation_id, agent })

    // Save assistant response to conversation history
    await db.collection('conversation_history').insertOne({
      student_email,
      conversation_id: conversation_id || null,
      role: 'assistant',
      content: result.response,
      agent: result.agent,
      tokens: result.tokens,
      timestamp: new Date(),
    })

    res.json(result)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[invoke] error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /history?student_email=<email>&limit=<n>
 * Returns recent conversation history.
 */
router.get('/history', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  if (!email) {
    res.status(400).json({ error: 'student_email is required' })
    return
  }

  const limit = parseInt(req.query.limit as string) || 50

  try {
    const db = await getMongoDb()
    const history = await db
      .collection('conversation_history')
      .find({ student_email: email })
      .sort({ timestamp: -1 })
      .limit(limit)
      .toArray()

    res.json(history.reverse())
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})
