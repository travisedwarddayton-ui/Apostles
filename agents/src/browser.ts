/**
 * Browser singletons for Dio agents.
 *
 * Two separate browser instances:
 *
 * 1. getBrowser() / getPage() — used by agent tools (openclaw.ts).
 *    Connects to OpenClaw via CDP. OpenClaw is the framework for ALL agent-driven
 *    portal integrations (email, LMS, SIS). No fallback to in-container Chromium —
 *    if OpenClaw is unreachable, agents must fail loudly so the operator can
 *    restart the openclaw container instead of silently degrading.
 *
 * 2. getLoginBrowser() — dedicated headless Chromium instance for server-side
 *    login automation (university portal SSO capture).  Always headless, never CDP.
 *    Isolated from agent browser activity so login pages don't interfere with agent tools.
 *    This is server-side login orchestration, not an agent tool, so it stays
 *    on direct puppeteer-launched Chromium.
 *
 * Chrome CDP security rejects non-IP, non-localhost Host headers.
 * We DNS-resolve the CDP hostname to an IP before connecting.
 */

import puppeteer, { type Browser, type Page } from 'puppeteer-core'
import * as dns from 'node:dns/promises'

const CDP_URL_RAW = process.env.OPENCLAW_CDP_URL ?? ''
const CHROMIUM_PATH = process.env.CHROMIUM_PATH ?? '/usr/bin/chromium'

const HEADLESS_ARGS = [
  '--no-sandbox',
  '--disable-setuid-sandbox',
  '--disable-dev-shm-usage',
  '--disable-gpu',
  '--disable-extensions',
  '--disable-background-networking',
]

async function resolveCdpUrl(raw: string): Promise<string> {
  try {
    const url = new URL(raw)
    const isIp = /^\d+\.\d+\.\d+\.\d+$/.test(url.hostname)
    if (!isIp && url.hostname !== 'localhost') {
      const { address } = await dns.lookup(url.hostname)
      url.hostname = address
      return url.toString()
    }
  } catch (err) {
    throw new Error(
      `OPENCLAW_CDP_URL is set but invalid (${raw}): ${err instanceof Error ? err.message : String(err)}`,
    )
  }
  return raw
}

// ---------------------------------------------------------------------------
// Agent browser — REQUIRES OpenClaw. No silent fallback.
// ---------------------------------------------------------------------------

let _agentBrowser: Browser | null = null

export async function getBrowser(): Promise<Browser> {
  if (_agentBrowser?.connected) return _agentBrowser

  if (!CDP_URL_RAW) {
    throw new Error(
      'OPENCLAW_CDP_URL is not set. The agent browser requires OpenClaw — ' +
      'set OPENCLAW_CDP_URL (e.g. http://openclaw:18800) and ensure the ' +
      'openclaw service is healthy.',
    )
  }

  let cdpUrl: string
  try {
    cdpUrl = await resolveCdpUrl(CDP_URL_RAW)
  } catch (err) {
    throw new Error(
      `Cannot resolve OpenClaw CDP URL (${CDP_URL_RAW}): ` +
      `${err instanceof Error ? err.message : String(err)}`,
    )
  }

  try {
    _agentBrowser = await puppeteer.connect({ browserURL: cdpUrl, defaultViewport: null })
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    throw new Error(
      `OpenClaw browser unavailable at ${cdpUrl} — agent operations cannot proceed. ` +
      `Underlying error: ${msg}. ` +
      `Check the openclaw container: 'docker compose logs openclaw' and ` +
      `'docker compose ps openclaw'.`,
    )
  }

  _agentBrowser.on('disconnected', () => {
    console.warn('[browser] OpenClaw CDP disconnected — agent will reconnect on next call')
    _agentBrowser = null
  })
  return _agentBrowser
}

export async function getPage(): Promise<Page> {
  const browser = await getBrowser()
  const pages = await browser.pages()
  const page = pages.find(p => !p.isClosed()) ?? await browser.newPage()
  return page
}

// ---------------------------------------------------------------------------
// Login browser — always headless (server-side SSO orchestration).
// ---------------------------------------------------------------------------

let _loginBrowser: Browser | null = null

export async function getLoginBrowser(): Promise<Browser> {
  if (_loginBrowser?.connected) return _loginBrowser

  _loginBrowser = await puppeteer.launch({
    executablePath: CHROMIUM_PATH,
    args: HEADLESS_ARGS,
    headless: true,
  })
  _loginBrowser.on('disconnected', () => { _loginBrowser = null })
  return _loginBrowser
}
