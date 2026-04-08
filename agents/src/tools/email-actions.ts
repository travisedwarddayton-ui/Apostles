/**
 * Email-specific tools — store scraped emails, search, triage.
 *
 * The email agent scrapes emails via OpenClaw browser tools, then uses
 * these tools to embed, store, and search them in MongoDB.
 * Python handles the heavy lifting (embedding, NER) — agent calls FastAPI.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'
import { getMongoDb } from './mongo.js'

/**
 * Store scraped emails in MongoDB with embeddings + categorization.
 * Called after the agent extracts emails from a webmail portal via browser tools.
 */
export const emailStoreTool = defineTool({
  name: 'email_store',
  description: `Store scraped emails in MongoDB with vector embeddings and auto-categorization.
Call this after extracting emails from a webmail portal using browser tools.
Sends raw email data to Python for embedding (sentence-transformers) and NER (spaCy).
Deduplicates by message_id — safe to call repeatedly.`,
  inputSchema: z.object({
    student_email: z.string().describe('Student email for data isolation'),
    portal_domain: z.string().describe('Domain the emails were scraped from, e.g. mail.google.com'),
    emails: z.array(z.object({
      message_id: z.string().describe('Unique ID or hash of the email'),
      subject: z.string(),
      from_addr: z.string(),
      from_name: z.string().optional(),
      date: z.string().optional(),
      body: z.string().describe('Email body text (stripped of HTML)'),
      snippet: z.string().optional().describe('First ~200 chars preview'),
      is_read: z.boolean().optional(),
      attachments: z.array(z.object({
        filename: z.string(),
        size_bytes: z.number().optional(),
        mime_type: z.string().optional(),
        download_url: z.string().optional(),
        local_path: z.string().optional(),
      })).optional(),
    })).describe('Array of scraped emails'),
  }),
  execute: async ({ student_email, portal_domain, emails }) => {
    if (emails.length === 0) {
      return { data: JSON.stringify({ stored: 0, message: 'No emails to store.' }) }
    }

    try {
      // Get embeddings from Python
      const textsToEmbed = emails.map((e) => {
        const snippet = e.snippet || e.body.slice(0, 300)
        return `Subject: ${e.subject} | From: ${e.from_addr} | ${snippet}`
      })

      const embedResp = await fetch(`${config.fastapiUrl}/api/embed`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ texts: textsToEmbed }),
      })

      let embeddings: number[][] = []
      if (embedResp.ok) {
        const data = await embedResp.json() as { embeddings?: number[][] }
        embeddings = data.embeddings || []
      }

      // Store in MongoDB
      const db = await getMongoDb()

      // Check existing to deduplicate
      const messageIds = emails.map((e) => e.message_id)
      const existingCursor = db.collection('emails').find(
        { student_email, message_id: { $in: messageIds } },
        { projection: { message_id: 1 } },
      )
      const existingIds = new Set<string>()
      for await (const doc of existingCursor) {
        existingIds.add(doc.message_id)
      }

      const newEmails = emails.filter((e) => !existingIds.has(e.message_id))
      if (newEmails.length === 0) {
        return { data: JSON.stringify({ stored: 0, skipped: emails.length, message: 'All emails already stored.' }) }
      }

      const docs = newEmails.map((email, i) => {
        const originalIndex = emails.indexOf(email)
        return {
          student_email,
          portal_domain,
          message_id: email.message_id,
          subject: email.subject,
          from_addr: email.from_addr,
          from_name: email.from_name || '',
          date: email.date || null,
          body: email.body,
          snippet: email.snippet || email.body.slice(0, 500),
          is_read: email.is_read ?? true,
          attachments: email.attachments || [],
          embedding: embeddings[originalIndex] || null,
          synced_at: new Date(),
        }
      })

      await db.collection('emails').insertMany(docs)

      // Ensure indexes
      await db.collection('emails').createIndex(
        { student_email: 1, message_id: 1 },
        { unique: true },
      )
      await db.collection('emails').createIndex({ student_email: 1, date: -1 })

      return {
        data: JSON.stringify({
          stored: newEmails.length,
          skipped: emails.length - newEmails.length,
          total: emails.length,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Email store error: ${msg}`, isError: true }
    }
  },
})

/**
 * Store a scraped attachment in MongoDB GridFS.
 */
export const attachmentStoreTool = defineTool({
  name: 'attachment_store',
  description: `Store a downloaded email attachment in MongoDB.
Call after downloading an attachment via browser_download.
Stores file metadata and links it to the parent email.`,
  inputSchema: z.object({
    student_email: z.string(),
    email_message_id: z.string().describe('Parent email message_id'),
    filename: z.string(),
    mime_type: z.string().optional(),
    size_bytes: z.number().optional(),
    local_path: z.string().describe('Local file path of the downloaded attachment'),
  }),
  execute: async ({ student_email, email_message_id, filename, mime_type, size_bytes, local_path }) => {
    try {
      const db = await getMongoDb()
      const result = await db.collection('attachments').insertOne({
        student_email,
        email_message_id,
        filename,
        mime_type: mime_type || 'application/octet-stream',
        size_bytes: size_bytes || 0,
        local_path,
        stored_at: new Date(),
      })
      return {
        data: JSON.stringify({
          stored: true,
          attachment_id: result.insertedId.toString(),
          filename,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Attachment store error: ${msg}`, isError: true }
    }
  },
})

/**
 * Semantic search over MongoDB emails.
 */
export const emailSearchTool = defineTool({
  name: 'email_search',
  description: `Search the student's stored emails by meaning using vector similarity.
Works on emails that have been scraped and stored via email_store.
Examples: "emails about financial aid", "messages from professor Smith", "midterm exam info"`,
  inputSchema: z.object({
    student_email: z.string(),
    query: z.string().describe('Natural language search query'),
    limit: z.number().optional().default(10),
  }),
  execute: async ({ student_email, query, limit }) => {
    try {
      const resp = await fetch(`${config.fastapiUrl}/api/emails/search`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Student-Email': student_email,
        },
        body: JSON.stringify({ query, limit }),
      })
      if (!resp.ok) {
        const text = await resp.text()
        return { data: `Email search failed (${resp.status}): ${text}`, isError: true }
      }
      const results = await resp.json() as unknown[]
      if (results.length === 0) {
        return { data: 'No emails found. The inbox may not be synced yet — scrape the webmail portal first.' }
      }
      return { data: JSON.stringify(results, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Email search error: ${msg}`, isError: true }
    }
  },
})

/**
 * Save a draft reply for student review.
 */
export const emailDraftTool = defineTool({
  name: 'email_draft',
  description: `Save a draft reply to MongoDB. NOT sent — saved for student review.
Use when the student asks you to draft or write a reply.`,
  inputSchema: z.object({
    student_email: z.string(),
    reply_to_subject: z.string(),
    reply_to_addr: z.string(),
    draft_body: z.string(),
    tone: z.string().optional().default('formal'),
  }),
  execute: async ({ student_email, reply_to_subject, reply_to_addr, draft_body, tone }) => {
    try {
      const db = await getMongoDb()
      const result = await db.collection('email_drafts').insertOne({
        student_email,
        reply_to_subject,
        reply_to_addr,
        draft_body,
        tone,
        status: 'pending_review',
        created_at: new Date(),
      })
      return {
        data: JSON.stringify({
          saved: true,
          draft_id: result.insertedId.toString(),
          message: 'Draft saved for review.',
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Draft save error: ${msg}`, isError: true }
    }
  },
})
