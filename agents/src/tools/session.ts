/**
 * Session management — capture, store, validate, inject portal cookies.
 *
 * When a student logs into their university portal through Dio, the portal
 * sets cookies. These cookies are the session. We capture them, store in
 * MongoDB, inject them into agent browser requests, and handle expiry.
 *
 * MongoDB collection: portal_sessions
 * {
 *   student_email,
 *   university_domain,
 *   cookies: [{name, value, domain, path, expires, httpOnly, secure, sameSite}],
 *   captured_at,
 *   expires_at,       // earliest meaningful cookie expiry
 *   last_validated_at, // last time we confirmed the session is live
 *   status: "active" | "expired" | "invalid"
 * }
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getMongoDb } from './mongo.js'

const COLLECTION = 'portal_sessions'

const cookieSchema = z.object({
  name: z.string(),
  value: z.string(),
  domain: z.string().optional(),
  path: z.string().optional().default('/'),
  expires: z.string().optional().describe('ISO date string, or "session" for session cookies'),
  httpOnly: z.boolean().optional().default(false),
  secure: z.boolean().optional().default(false),
  sameSite: z.enum(['Strict', 'Lax', 'None']).optional(),
})

// ---------------------------------------------------------------------------
// Session capture — called after student authenticates through Dio
// ---------------------------------------------------------------------------

export const sessionCaptureTool = defineTool({
  name: 'session_capture',
  description: `Capture cookies from the browser after the student logs into their university portal.
Call this immediately after a successful login. Extracts all cookies from the browser context
and stores them in MongoDB for reuse by all agents.

The earliest cookie expiry becomes the session expiry. Session cookies (no expiry) are treated
as valid for 8 hours from capture.`,
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string().describe('e.g. heritage.edu'),
    cookies: z.array(cookieSchema).describe('All cookies from the browser context'),
    portal_url: z.string().describe('The portal URL the student logged into'),
  }),
  execute: async ({ student_email, university_domain, cookies, portal_url }) => {
    try {
      const db = await getMongoDb()
      const now = new Date()

      // Compute session expiry from cookie expiry dates
      // Session cookies (no expires) get 8-hour default
      const DEFAULT_SESSION_HOURS = 8
      const defaultExpiry = new Date(now.getTime() + DEFAULT_SESSION_HOURS * 60 * 60 * 1000)

      let earliestExpiry = defaultExpiry
      for (const cookie of cookies) {
        if (cookie.expires && cookie.expires !== 'session') {
          const exp = new Date(cookie.expires)
          if (exp < earliestExpiry && exp > now) {
            earliestExpiry = exp
          }
        }
      }

      await db.collection(COLLECTION).updateOne(
        { student_email, university_domain },
        {
          $set: {
            student_email,
            university_domain,
            portal_url,
            cookies,
            captured_at: now,
            expires_at: earliestExpiry,
            last_validated_at: now,
            status: 'active',
          },
        },
        { upsert: true },
      )

      const ttlMinutes = Math.round((earliestExpiry.getTime() - now.getTime()) / 60000)

      return {
        data: JSON.stringify({
          captured: true,
          cookie_count: cookies.length,
          expires_at: earliestExpiry.toISOString(),
          ttl_minutes: ttlMinutes,
          university_domain,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Session capture error: ${msg}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Session load — inject stored cookies into agent browser context
// ---------------------------------------------------------------------------

export const sessionLoadTool = defineTool({
  name: 'session_load',
  description: `Load stored portal session cookies for a student.
Returns cookies to inject into the browser before navigating to the portal.
Also checks if the session has expired.

If status is "expired" or "invalid", the student must re-login through Dio.
If status is "active", inject the cookies and proceed.`,
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
  }),
  execute: async ({ student_email, university_domain }) => {
    try {
      const db = await getMongoDb()
      const session = await db.collection(COLLECTION).findOne({
        student_email,
        university_domain,
      })

      if (!session) {
        return {
          data: JSON.stringify({
            found: false,
            status: 'none',
            message: 'No session found. Student needs to log in through Dio.',
          }),
        }
      }

      const now = new Date()
      const expiresAt = new Date(session.expires_at)

      if (expiresAt <= now) {
        // Mark as expired
        await db.collection(COLLECTION).updateOne(
          { student_email, university_domain },
          { $set: { status: 'expired' } },
        )
        return {
          data: JSON.stringify({
            found: true,
            status: 'expired',
            expired_at: session.expires_at,
            message: 'Session expired. Student needs to re-login through Dio.',
          }),
        }
      }

      // Session is active — return cookies for injection
      const ttlMinutes = Math.round((expiresAt.getTime() - now.getTime()) / 60000)

      return {
        data: JSON.stringify({
          found: true,
          status: 'active',
          cookies: session.cookies,
          portal_url: session.portal_url,
          ttl_minutes: ttlMinutes,
          expires_at: session.expires_at,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Session load error: ${msg}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Session validate — check if a session is still alive by hitting the portal
// ---------------------------------------------------------------------------

export const sessionValidateTool = defineTool({
  name: 'session_validate',
  description: `Validate that a stored session is still active by navigating to the portal.
Uses browser_navigate with the stored cookies, then checks if the page shows
an authenticated state (vs a login redirect).

Call this before a long scraping operation to avoid wasting time with dead cookies.
Updates the session status in MongoDB.`,
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
  }),
  execute: async ({ student_email, university_domain }) => {
    // This tool orchestrates: load session → inject cookies → navigate → check
    // The actual validation happens via browser tools called by the agent
    // This just provides the intent — the agent follows through with browser_navigate
    try {
      const db = await getMongoDb()
      const session = await db.collection(COLLECTION).findOne({
        student_email,
        university_domain,
      })

      if (!session || session.status !== 'active') {
        return {
          data: JSON.stringify({
            valid: false,
            reason: session ? `Session status: ${session.status}` : 'No session found',
            action: 'Student must re-login through Dio.',
          }),
        }
      }

      // Return session info so the agent can do the actual browser validation
      return {
        data: JSON.stringify({
          needs_browser_check: true,
          portal_url: session.portal_url,
          cookie_count: session.cookies.length,
          ttl_minutes: Math.round(
            (new Date(session.expires_at).getTime() - Date.now()) / 60000,
          ),
          instructions: 'Navigate to portal_url with these cookies. If you see a login page, mark session as invalid. If you see the portal dashboard, session is valid.',
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Session validate error: ${msg}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Session invalidate — mark a session as dead
// ---------------------------------------------------------------------------

export const sessionInvalidateTool = defineTool({
  name: 'session_invalidate',
  description: `Mark a stored session as invalid. Call this when:
- The portal redirected to a login page (session expired server-side)
- A 401/403 was returned
- Cookie injection failed
The student will need to re-login through Dio.`,
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
    reason: z.string().describe('Why the session is being invalidated'),
  }),
  execute: async ({ student_email, university_domain, reason }) => {
    try {
      const db = await getMongoDb()
      await db.collection(COLLECTION).updateOne(
        { student_email, university_domain },
        {
          $set: {
            status: 'invalid',
            invalidated_at: new Date(),
            invalidation_reason: reason,
          },
        },
      )
      return {
        data: JSON.stringify({
          invalidated: true,
          message: 'Session marked invalid. Student must re-login through Dio.',
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Session invalidate error: ${msg}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Session refresh — extend session by re-capturing cookies after activity
// ---------------------------------------------------------------------------

export const sessionRefreshTool = defineTool({
  name: 'session_refresh',
  description: `Update stored cookies after browser activity.
Portals often set new/updated cookies during navigation (CSRF tokens, session renewal).
Call this after a successful scraping run to keep the session fresh.`,
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
    cookies: z.array(cookieSchema).describe('Current cookies from browser context'),
  }),
  execute: async ({ student_email, university_domain, cookies }) => {
    try {
      const db = await getMongoDb()
      const now = new Date()

      const DEFAULT_SESSION_HOURS = 8
      const defaultExpiry = new Date(now.getTime() + DEFAULT_SESSION_HOURS * 60 * 60 * 1000)

      let earliestExpiry = defaultExpiry
      for (const cookie of cookies) {
        if (cookie.expires && cookie.expires !== 'session') {
          const exp = new Date(cookie.expires)
          if (exp < earliestExpiry && exp > now) {
            earliestExpiry = exp
          }
        }
      }

      await db.collection(COLLECTION).updateOne(
        { student_email, university_domain },
        {
          $set: {
            cookies,
            expires_at: earliestExpiry,
            last_validated_at: now,
            status: 'active',
          },
        },
      )

      return {
        data: JSON.stringify({
          refreshed: true,
          cookie_count: cookies.length,
          new_expiry: earliestExpiry.toISOString(),
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Session refresh error: ${msg}`, isError: true }
    }
  },
})
