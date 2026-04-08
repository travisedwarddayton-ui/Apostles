/**
 * OpenClaw browser automation tools.
 *
 * These give agents visual browser control — navigate, extract, fill forms,
 * screenshot, and learn patterns. No hardcoded selectors; the LLM interprets
 * the page visually and adapts to layout changes.
 *
 * Phase 1: Stub implementations that describe the interface.
 * Phase 2: Wire to actual OpenClaw headless browser (Chromium + LLM).
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import * as fs from 'node:fs/promises'
import * as path from 'node:path'

const SKILLS_DIR = path.resolve(import.meta.dirname, '../../skills')

// ---------------------------------------------------------------------------
// Browser tools
// ---------------------------------------------------------------------------

export const browserNavigateTool = defineTool({
  name: 'browser_navigate',
  description: `Navigate the headless browser to a URL and wait for the page to load.
Returns the page title and a text summary of visible elements.
Use this to open webmail portals, university sites, or any URL.`,
  inputSchema: z.object({
    url: z.string().describe('URL to navigate to'),
    wait_ms: z.number().optional().default(3000).describe('Wait time after navigation (ms)'),
  }),
  execute: async ({ url, wait_ms }) => {
    // TODO: Wire to OpenClaw browser instance
    return {
      data: JSON.stringify({
        status: 'navigated',
        url,
        title: '[OpenClaw not yet connected — stub response]',
        wait_ms,
      }),
    }
  },
})

export const browserExtractTool = defineTool({
  name: 'browser_extract',
  description: `Extract structured data from the current page using a natural language instruction.
The LLM interprets the visual layout — no CSS selectors needed.
Examples:
  - "find all emails in the inbox — return subject, sender, date, preview for each"
  - "get the email body text and any attachment links"
  - "find the login form fields"
  - "list all assignment due dates on this page"
Returns structured JSON matching your instruction.`,
  inputSchema: z.object({
    instruction: z.string().describe('Natural language description of what to extract'),
    output_schema: z.record(z.unknown()).optional().describe('Expected output shape hint'),
  }),
  execute: async ({ instruction }) => {
    // TODO: Wire to OpenClaw — sends instruction + page screenshot to LLM
    return {
      data: JSON.stringify({
        status: 'extracted',
        instruction,
        result: '[OpenClaw not yet connected — stub response]',
      }),
    }
  },
})

export const browserFillTool = defineTool({
  name: 'browser_fill',
  description: `Fill form fields on the current page by description.
The LLM identifies the correct fields visually.
Examples:
  - "enter username in the email field and password in the password field"
  - "type 'search query' in the search box and press Enter"
  - "click the Sign In button"`,
  inputSchema: z.object({
    instruction: z.string().describe('What to fill or click'),
    fields: z.record(z.string()).optional().describe('Field descriptions → values, e.g. {"email": "student@edu.com", "password": "***"}'),
  }),
  execute: async ({ instruction }) => {
    // TODO: Wire to OpenClaw
    return {
      data: JSON.stringify({
        status: 'filled',
        instruction,
        result: '[OpenClaw not yet connected — stub response]',
      }),
    }
  },
})

export const browserScreenshotTool = defineTool({
  name: 'browser_screenshot',
  description: `Take a screenshot of the current page for visual analysis.
Use when extraction is ambiguous or you need to understand the page layout.
Returns a base64 image that can be analyzed.`,
  inputSchema: z.object({
    full_page: z.boolean().optional().default(false).describe('Capture full page or just viewport'),
  }),
  execute: async () => {
    // TODO: Wire to OpenClaw
    return {
      data: JSON.stringify({
        status: 'screenshot_taken',
        result: '[OpenClaw not yet connected — stub response]',
      }),
    }
  },
})

export const browserClickTool = defineTool({
  name: 'browser_click',
  description: `Click an element on the page described in natural language.
Examples:
  - "click the Next button"
  - "click the first email in the inbox list"
  - "click the attachment download link"
  - "click the Sign In button"`,
  inputSchema: z.object({
    target: z.string().describe('Natural language description of what to click'),
  }),
  execute: async ({ target }) => {
    // TODO: Wire to OpenClaw
    return {
      data: JSON.stringify({
        status: 'clicked',
        target,
        result: '[OpenClaw not yet connected — stub response]',
      }),
    }
  },
})

export const browserDownloadTool = defineTool({
  name: 'browser_download',
  description: `Download a file (attachment) from the current page.
Identifies the download link visually or by URL, downloads it,
and returns metadata (filename, size, mime type, local path).
The file is stored temporarily for processing.`,
  inputSchema: z.object({
    target: z.string().describe('Description of what to download, or direct URL'),
  }),
  execute: async ({ target }) => {
    // TODO: Wire to OpenClaw + file download
    return {
      data: JSON.stringify({
        status: 'downloaded',
        target,
        result: '[OpenClaw not yet connected — stub response]',
      }),
    }
  },
})

// ---------------------------------------------------------------------------
// Skill learning tools (self-evolution)
// ---------------------------------------------------------------------------

export const skillSaveTool = defineTool({
  name: 'skill_save',
  description: `Save a learned navigation/extraction pattern as a reusable skill.
Skills are stored per portal type (gmail, outlook, canvas, etc.) and per domain.
When you successfully navigate a portal, save the steps so you can skip discovery next time.
Skill format: ordered list of steps with tool name + parameters.`,
  inputSchema: z.object({
    portal_type: z.string().describe('Portal category: gmail, outlook, yahoo, university_webmail, canvas, schoology, blackboard'),
    domain: z.string().describe('Specific domain, e.g. mail.google.com, outlook.office.com, portal.heritage.edu'),
    skill_name: z.string().describe('What this skill does, e.g. "login_and_list_inbox", "extract_email_body"'),
    steps: z.array(z.object({
      tool: z.string().describe('Tool name to call'),
      params: z.record(z.unknown()).describe('Parameters for the tool'),
      description: z.string().describe('What this step does'),
    })).describe('Ordered list of steps'),
  }),
  execute: async ({ portal_type, domain, skill_name, steps }) => {
    try {
      const dir = path.join(SKILLS_DIR, portal_type)
      await fs.mkdir(dir, { recursive: true })

      const filename = `${domain.replace(/[^a-zA-Z0-9.-]/g, '_')}_${skill_name}.json`
      const filepath = path.join(dir, filename)

      const skill = {
        portal_type,
        domain,
        skill_name,
        steps,
        learned_at: new Date().toISOString(),
        success_count: 0,
        fail_count: 0,
      }

      await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
      return { data: JSON.stringify({ saved: true, path: filepath }) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Skill save error: ${msg}`, isError: true }
    }
  },
})

export const skillLoadTool = defineTool({
  name: 'skill_load',
  description: `Load a previously learned navigation pattern for a portal.
Returns the skill steps if found, or null if no skill exists for this domain.
If no skill exists, you'll need to discover the navigation pattern from scratch using browser tools.

Skills are auto-invalidated after 3 consecutive failures (portal may have changed).
After a successful run using a skill, call skill_load with outcome="success".
After a failed run, call with outcome="failure" — at 3 failures the skill is deleted and you must re-discover.`,
  inputSchema: z.object({
    portal_type: z.string().describe('Portal category: gmail, outlook, yahoo, university_webmail, canvas, etc.'),
    domain: z.string().describe('Specific domain'),
    skill_name: z.string().describe('Skill to load, e.g. "login_and_list_inbox"'),
    outcome: z.enum(['load', 'success', 'failure']).default('load').describe(
      '"load" = just fetch the steps, "success" = record this use worked, "failure" = record this use failed'
    ),
  }),
  execute: async ({ portal_type, domain, skill_name, outcome = 'load' }) => {
    try {
      const filename = `${domain.replace(/[^a-zA-Z0-9.-]/g, '_')}_${skill_name}.json`
      const filepath = path.join(SKILLS_DIR, portal_type, filename)

      const content = await fs.readFile(filepath, 'utf-8')
      const skill = JSON.parse(content)

      if (outcome === 'success') {
        skill.success_count = (skill.success_count || 0) + 1
        skill.consecutive_failures = 0
        skill.last_success_at = new Date().toISOString()
        await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
        return { data: JSON.stringify({ recorded: 'success', success_count: skill.success_count }) }
      }

      if (outcome === 'failure') {
        skill.fail_count = (skill.fail_count || 0) + 1
        skill.consecutive_failures = (skill.consecutive_failures || 0) + 1
        skill.last_failure_at = new Date().toISOString()

        if (skill.consecutive_failures >= 3) {
          // Auto-invalidate — portal nav likely changed
          await fs.unlink(filepath).catch(() => {})
          return {
            data: JSON.stringify({
              invalidated: true,
              reason: `Skill failed ${skill.consecutive_failures} times consecutively. Deleted. Re-discover the navigation pattern from scratch and save a new skill.`,
            }),
          }
        }

        await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
        return {
          data: JSON.stringify({
            recorded: 'failure',
            fail_count: skill.fail_count,
            consecutive_failures: skill.consecutive_failures,
            warning: skill.consecutive_failures >= 2 ? 'One more failure will invalidate this skill.' : undefined,
          }),
        }
      }

      // outcome === 'load' — just return the steps
      return { data: JSON.stringify(skill) }
    } catch {
      return { data: JSON.stringify({ found: false, message: 'No skill found. Discover the portal pattern from scratch.' }) }
    }
  },
})

export const skillListTool = defineTool({
  name: 'skill_list',
  description: `List all learned skills for a portal type or all portal types.
Useful to see what portals we already know how to navigate.`,
  inputSchema: z.object({
    portal_type: z.string().optional().describe('Filter by portal type, or omit for all'),
  }),
  execute: async ({ portal_type }) => {
    try {
      const searchDir = portal_type ? path.join(SKILLS_DIR, portal_type) : SKILLS_DIR
      const skills: string[] = []

      async function walk(dir: string) {
        try {
          const entries = await fs.readdir(dir, { withFileTypes: true })
          for (const entry of entries) {
            if (entry.isDirectory()) {
              await walk(path.join(dir, entry.name))
            } else if (entry.name.endsWith('.json')) {
              skills.push(path.join(dir, entry.name).replace(SKILLS_DIR + '/', ''))
            }
          }
        } catch { /* directory doesn't exist yet */ }
      }

      await walk(searchDir)
      return { data: JSON.stringify({ skills, count: skills.length }) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Skill list error: ${msg}`, isError: true }
    }
  },
})
