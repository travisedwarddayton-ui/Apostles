/**
 * OpenClaw browser automation tools — wired to the running Brave/Chrome instance via CDP.
 *
 * The host machine runs OpenClaw with a Brave browser exposing CDP on port 18800.
 * From inside Docker, we reach it at OPENCLAW_CDP_URL (host.docker.internal:18800).
 *
 * Uses puppeteer-core — no browser binary needed, connects to the existing instance.
 * Browser singleton lives in browser.ts; imported here and in server.ts (login flow).
 */

import { type Page } from 'puppeteer-core'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import * as fs from 'node:fs/promises'
import * as path from 'node:path'
import { getBrowser, getPage } from '../browser.js'

const SKILLS_DIR = path.resolve(import.meta.dirname, '../../skills')

// ---------------------------------------------------------------------------
// Accessibility snapshot helper — returns a text ARIA tree with ref numbers
// so the agent can reference elements to click/fill without CSS selectors.
// ---------------------------------------------------------------------------

async function getSnapshot(page: Page): Promise<string> {
  const tree = await page.accessibility.snapshot({ interestingOnly: true })
  if (!tree) return '(empty page)'

  let ref = 0
  function walk(node: any, depth: number): string {
    const indent = '  '.repeat(depth)
    const label = [
      node.role,
      node.name ? `"${node.name}"` : null,
      node.value ? `value="${node.value}"` : null,
      node.checked !== undefined ? `checked=${node.checked}` : null,
      node.disabled ? 'disabled' : null,
    ].filter(Boolean).join(' ')
    let out = `${indent}[ref=${ref++}] ${label}\n`
    for (const child of node.children ?? []) out += walk(child, depth + 1)
    return out
  }

  return walk(tree, 0)
}

// ---------------------------------------------------------------------------
// browser_navigate
// ---------------------------------------------------------------------------

export const browserNavigateTool = defineTool({
  name: 'browser_navigate',
  description: `Navigate the browser to a URL and wait for the page to load.
Returns the page title and an accessibility tree (with ref numbers) of the visible page.
Use ref numbers from the snapshot to click or fill elements.`,
  inputSchema: z.object({
    url: z.string().describe('URL to navigate to'),
    wait_ms: z.number().optional().default(2000).describe('Extra wait after load (ms)'),
  }),
  execute: async ({ url, wait_ms = 2000 }) => {
    try {
      const page = await getPage()
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
      if (wait_ms > 0) await new Promise(r => setTimeout(r, wait_ms))
      const title = await page.title()
      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'navigated',
          url: page.url(),
          title,
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_navigate error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_snapshot — get the current page state without navigating
// ---------------------------------------------------------------------------

export const browserSnapshotTool = defineTool({
  name: 'browser_snapshot',
  description: `Get the current page's accessibility tree without navigating.
Returns title, URL, and a snapshot with ref numbers.
Call this any time you need to see the current page state after an action.`,
  inputSchema: z.object({}),
  execute: async () => {
    try {
      const page = await getPage()
      const title = await page.title()
      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({ title, url: page.url(), snapshot }),
      }
    } catch (err: unknown) {
      return { data: `browser_snapshot error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_extract — get page text content + all links for LLM to parse
// ---------------------------------------------------------------------------

export const browserExtractTool = defineTool({
  name: 'browser_extract',
  description: `Extract structured content from the current page.
Returns the page's full text content, all links (href + text), and the accessibility snapshot.
Use your judgment to pull out what the instruction asks for from the returned content.
Examples:
  - "find all course names and links on this page"
  - "get the syllabus text and every resource link"
  - "list all assignments with due dates"`,
  inputSchema: z.object({
    instruction: z.string().describe('What to extract — used to guide your interpretation of the returned content'),
    output_schema: z.record(z.unknown()).optional(),
  }),
  execute: async ({ instruction }) => {
    try {
      const page = await getPage()

      // Get all links with text and href
      const links = await page.evaluate(() => {
        return Array.from(document.querySelectorAll('a[href]')).map(a => ({
          text: (a as HTMLAnchorElement).textContent?.trim().slice(0, 200) ?? '',
          href: (a as HTMLAnchorElement).href,
        })).filter(l => l.href && !l.href.startsWith('javascript:'))
      })

      // Get all text content, stripping scripts/styles
      const bodyText = await page.evaluate(() => {
        const clone = document.body.cloneNode(true) as HTMLElement
        clone.querySelectorAll('script, style, noscript').forEach(el => el.remove())
        return (clone.textContent ?? '').replace(/\s+/g, ' ').trim().slice(0, 8000)
      })

      const snapshot = await getSnapshot(page)

      return {
        data: JSON.stringify({
          instruction,
          url: page.url(),
          title: await page.title(),
          body_text: bodyText,
          links,
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_extract error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_click — click an element by ref number or visible text
// ---------------------------------------------------------------------------

export const browserClickTool = defineTool({
  name: 'browser_click',
  description: `Click an element on the current page.
Specify either:
- ref: the ref number from a snapshot (e.g. 12)
- target: visible text of the element to click (e.g. "Syllabus", "Next")
After clicking, waits for navigation or DOM change, then returns updated snapshot.`,
  inputSchema: z.object({
    target: z.string().describe('Visible text of the element to click'),
    ref: z.number().optional().describe('Ref number from snapshot (preferred over text)'),
  }),
  execute: async ({ target, ref }) => {
    try {
      const page = await getPage()

      if (ref !== undefined) {
        // Find element by walking accessibility tree and matching ref index
        const clicked = await page.evaluate((refIdx: number) => {
          // Build a flat list of all interactive/named elements in DOM order
          const walker = document.createTreeWalker(
            document.body,
            NodeFilter.SHOW_ELEMENT,
            {
              acceptNode: (node: Element) => {
                const tag = node.tagName.toLowerCase()
                if (['a', 'button', 'input', 'select', 'textarea', 'label'].includes(tag)) return NodeFilter.FILTER_ACCEPT
                if ((node as HTMLElement).getAttribute('role')?.match(/button|link|menuitem|tab|option/)) return NodeFilter.FILTER_ACCEPT
                return NodeFilter.FILTER_SKIP
              },
            } as any,
          )
          const els: Element[] = []
          let n: Node | null
          while ((n = walker.nextNode())) els.push(n as Element)
          const el = els[refIdx] as HTMLElement | undefined
          if (!el) return false
          el.click()
          return true
        }, ref)

        if (!clicked) {
          return { data: `browser_click: no element found at ref=${ref}`, isError: true }
        }
      } else {
        // Click by visible text
        const clicked = await page.evaluate((text: string) => {
          const xpath = `//*[normalize-space(text())="${text}" or @aria-label="${text}" or @title="${text}"]`
          const result = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null)
          const el = result.singleNodeValue as HTMLElement | null
          if (el) { el.click(); return true }
          // Fallback: partial text match on links and buttons
          for (const el of Array.from(document.querySelectorAll('a, button, [role="button"], [role="link"]'))) {
            if ((el as HTMLElement).textContent?.trim().toLowerCase().includes(text.toLowerCase())) {
              (el as HTMLElement).click()
              return true
            }
          }
          return false
        }, target)

        if (!clicked) {
          return { data: `browser_click: could not find element with text "${target}"`, isError: true }
        }
      }

      // Wait for navigation or DOM settle
      await Promise.race([
        page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 5000 }).catch(() => {}),
        new Promise(r => setTimeout(r, 1500)),
      ])

      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'clicked',
          target,
          url: page.url(),
          title: await page.title(),
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_click error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_fill — fill form fields and optionally submit
// ---------------------------------------------------------------------------

export const browserFillTool = defineTool({
  name: 'browser_fill',
  description: `Fill form fields on the current page.
Pass a fields map of label/placeholder → value.
Set submit=true to press Enter or click the submit button after filling.`,
  inputSchema: z.object({
    instruction: z.string().describe('What to fill, e.g. "log into the portal"'),
    fields: z.record(z.string()).optional().describe('Field label/placeholder → value pairs'),
    submit: z.boolean().optional().default(false),
  }),
  execute: async ({ fields = {}, submit = false }) => {
    try {
      const page = await getPage()

      for (const [label, value] of Object.entries(fields)) {
        const filled = await page.evaluate((lbl: string, val: string) => {
          // Try input with matching placeholder, label, aria-label, name, id
          const inputs = Array.from(document.querySelectorAll('input, textarea, select'))
          for (const input of inputs as HTMLInputElement[]) {
            const match = [
              input.placeholder, input.name, input.id,
              input.getAttribute('aria-label'),
              document.querySelector(`label[for="${input.id}"]`)?.textContent,
            ].some(s => s?.toLowerCase().includes(lbl.toLowerCase()))
            if (match) {
              if (input.tagName === 'SELECT') {
                const sel = input as unknown as HTMLSelectElement
                const opt = Array.from(sel.options).find((o: HTMLOptionElement) =>
                  o.text.toLowerCase().includes(val.toLowerCase())
                )
                if (opt) sel.value = (opt as HTMLOptionElement).value
              } else {
                input.focus()
                input.value = val
                input.dispatchEvent(new Event('input', { bubbles: true }))
                input.dispatchEvent(new Event('change', { bubbles: true }))
              }
              return true
            }
          }
          return false
        }, label, value)

        if (!filled) {
          return { data: `browser_fill: could not find field matching "${label}"`, isError: true }
        }
      }

      if (submit) {
        await page.keyboard.press('Enter')
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 8000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 2000)),
        ])
      }

      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'filled',
          url: page.url(),
          title: await page.title(),
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_fill error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_screenshot
// ---------------------------------------------------------------------------

export const browserScreenshotTool = defineTool({
  name: 'browser_screenshot',
  description: `Take a screenshot of the current page.
Returns a base64-encoded PNG. Useful when the accessibility snapshot doesn't capture visual layout.`,
  inputSchema: z.object({
    full_page: z.boolean().optional().default(false),
  }),
  execute: async ({ full_page = false }) => {
    try {
      const page = await getPage()
      const buf = await page.screenshot({ fullPage: full_page, type: 'png' })
      const b64 = Buffer.from(buf).toString('base64')
      return {
        data: JSON.stringify({
          status: 'screenshot_taken',
          url: page.url(),
          title: await page.title(),
          image_base64: b64,
          mime_type: 'image/png',
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_screenshot error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_download — click a link and capture the download
// ---------------------------------------------------------------------------

export const browserDownloadTool = defineTool({
  name: 'browser_download',
  description: `Download a file from the current page by clicking a link matching the target description or URL.
Returns the file URL so it can be stored as a resource.`,
  inputSchema: z.object({
    target: z.string().describe('Text label or URL of the download link'),
  }),
  execute: async ({ target }) => {
    try {
      const page = await getPage()

      // Find the link href matching the target
      const href = await page.evaluate((t: string) => {
        const links = Array.from(document.querySelectorAll('a[href]')) as HTMLAnchorElement[]
        const match = links.find(l =>
          l.href.includes(t) ||
          l.textContent?.trim().toLowerCase().includes(t.toLowerCase()) ||
          l.getAttribute('aria-label')?.toLowerCase().includes(t.toLowerCase())
        )
        return match?.href ?? null
      }, target)

      if (!href) {
        return { data: `browser_download: no link found matching "${target}"`, isError: true }
      }

      return {
        data: JSON.stringify({
          status: 'resolved',
          url: href,
          target,
          note: 'URL resolved — pass to lms_graph_write as a resource.',
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_download error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Skill learning tools — filesystem backed, unchanged from original
// ---------------------------------------------------------------------------

export const skillSaveTool = defineTool({
  name: 'skill_save',
  description: `Save a learned navigation/extraction pattern as a reusable skill.
Skills are stored per portal type (gmail, outlook, canvas, etc.) and per domain.
When you successfully navigate a portal, save the steps so you can skip discovery next time.`,
  inputSchema: z.object({
    portal_type: z.string(),
    domain: z.string(),
    skill_name: z.string(),
    steps: z.array(z.object({
      tool: z.string(),
      params: z.record(z.unknown()),
      description: z.string(),
    })),
  }),
  execute: async ({ portal_type, domain, skill_name, steps }) => {
    try {
      const dir = path.join(SKILLS_DIR, portal_type)
      await fs.mkdir(dir, { recursive: true })
      const filename = `${domain.replace(/[^a-zA-Z0-9.-]/g, '_')}_${skill_name}.json`
      const filepath = path.join(dir, filename)
      const skill = { portal_type, domain, skill_name, steps, learned_at: new Date().toISOString(), success_count: 0, fail_count: 0 }
      await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
      return { data: JSON.stringify({ saved: true, path: filepath }) }
    } catch (err: unknown) {
      return { data: `skill_save error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const skillLoadTool = defineTool({
  name: 'skill_load',
  description: `Load a previously learned navigation pattern for a portal.
Returns the skill steps if found, or null if no skill exists for this domain.
Use outcome="success" or outcome="failure" to update the skill's track record.`,
  inputSchema: z.object({
    portal_type: z.string(),
    domain: z.string(),
    skill_name: z.string(),
    outcome: z.enum(['load', 'success', 'failure']).default('load'),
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
          await fs.unlink(filepath).catch(() => {})
          return { data: JSON.stringify({ invalidated: true, reason: `Skill failed ${skill.consecutive_failures} times. Deleted — re-discover.` }) }
        }
        await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
        return { data: JSON.stringify({ recorded: 'failure', consecutive_failures: skill.consecutive_failures }) }
      }

      return { data: JSON.stringify(skill) }
    } catch {
      return { data: JSON.stringify({ found: false, message: 'No skill found. Discover the portal pattern from scratch.' }) }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_get_cookies — extract cookies from the current page or a URL
// ---------------------------------------------------------------------------

export const browserGetCookiesTool = defineTool({
  name: 'browser_get_cookies',
  description: `Get cookies from the browser for a given URL (or the current page).
Use this to capture an existing authenticated session — e.g. if the student is already
logged into Brightspace in the browser, navigate there first then call this to grab the cookies.
Returns cookies in the format expected by session_capture.`,
  inputSchema: z.object({
    url: z.string().optional().describe('URL to navigate to before grabbing cookies. If omitted, grabs cookies from the current page.'),
    wait_ms: z.number().optional().default(2000).describe('Wait time after navigation before grabbing cookies (ms)'),
  }),
  execute: async ({ url, wait_ms = 2000 }) => {
    try {
      const page = await getPage()

      if (url) {
        await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
        if (wait_ms > 0) await new Promise(r => setTimeout(r, wait_ms))
      }

      const currentUrl = page.url()
      const title = await page.title()

      // Detect login redirect — if we ended up on a login page, session doesn't exist
      const isLoginPage = currentUrl.includes('login') || currentUrl.includes('auth') ||
        title.toLowerCase().includes('sign in') || title.toLowerCase().includes('log in')

      if (isLoginPage) {
        return {
          data: JSON.stringify({
            logged_in: false,
            url: currentUrl,
            title,
            message: 'Browser is on a login page — student is not logged in. Navigate to the portal and ask them to log in, then call browser_get_cookies again.',
          }),
        }
      }

      const cookies = await page.cookies()
      if (!cookies.length) {
        return {
          data: JSON.stringify({
            logged_in: false,
            url: currentUrl,
            message: 'No cookies found for this page.',
          }),
        }
      }

      // Format for session_capture
      const formatted = cookies.map(c => ({
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path,
        expires: c.expires !== -1 ? new Date(c.expires * 1000).toISOString() : 'session',
        httpOnly: c.httpOnly,
        secure: c.secure,
        sameSite: c.sameSite as 'Strict' | 'Lax' | 'None' | undefined,
      }))

      return {
        data: JSON.stringify({
          logged_in: true,
          url: currentUrl,
          title,
          cookie_count: formatted.length,
          cookies: formatted,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_get_cookies error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const skillListTool = defineTool({
  name: 'skill_list',
  description: 'List all learned skills for a portal type, or all portal types.',
  inputSchema: z.object({
    portal_type: z.string().optional(),
  }),
  execute: async ({ portal_type }) => {
    try {
      const searchDir = portal_type ? path.join(SKILLS_DIR, portal_type) : SKILLS_DIR
      const skills: string[] = []
      async function walk(dir: string) {
        try {
          for (const entry of await fs.readdir(dir, { withFileTypes: true })) {
            if (entry.isDirectory()) await walk(path.join(dir, entry.name))
            else if (entry.name.endsWith('.json')) skills.push(path.join(dir, entry.name).replace(SKILLS_DIR + '/', ''))
          }
        } catch { /* dir doesn't exist */ }
      }
      await walk(searchDir)
      return { data: JSON.stringify({ skills, count: skills.length }) }
    } catch (err: unknown) {
      return { data: `skill_list error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})
