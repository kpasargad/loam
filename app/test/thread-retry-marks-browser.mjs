// Run with LOAM_PLAYWRIGHT, LOAM_CHROME, and optionally THREAD_RETRY_EVIDENCE.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.THREAD_RETRY_EVIDENCE
if (out) await mkdir(out, { recursive: true })

const fixture = {
  kind: 'network_error',
  summary: 'The network failed while Sprout was replying.',
  note: 'Loam already retried this turn.',
  error: 'The network failed, and Loam had already retried this turn 4 times over about 7 minutes. ECONNRESET',
  retryable: true,
}

const browser = await chromium.launch({
  executablePath: process.env.LOAM_CHROME,
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
})
try {
  for (const width of [390, 1440]) {
    for (const mode of ['light', 'dark']) {
      const app = await oneProductFixture()
      const phone = width === 390
      const context = await browser.newContext({
        viewport: { width, height: phone ? 844 : 900 },
        colorScheme: mode, isMobile: phone, hasTouch: phone, serviceWorkers: 'block',
        reducedMotion: 'reduce',
      })
      try {
        const id = 'a-quieter-week'
        const json = (res, value) => {
          res.writeHead(200, { 'content-type': 'application/json' })
          res.end(JSON.stringify(value))
        }
        const appearance = { theme: 'latte', mode, size: 100, options: {} }
        app.routes['GET /v1/settings/appearance'] = (_, res) => json(res, { phone: appearance, desktop: appearance })
        app.routes[`GET /v1/threads/${id}`] = async (_, res) => {
          const record = await app.f.api('GET', `/threads/${id}`)
          record.thread.title = 'Fixture turn'
          record.messages = [{ id: 'm1', author: 'you', kind: 'message',
                               at: '2026-01-01T13:00:00Z', text: 'Can you take a look at this screenshot?' }]
          record.latest_id = 'm1'
          record.marks = [{
            persona: 'sprout', text: `Sprout's turn failed: ${fixture.error}`,
            at: '2026-01-01T13:01:00Z', kind: fixture.kind, provider: 'opencode',
            error: fixture.error, message_id: 'm1', retryable: fixture.retryable,
          }]
          json(res, record)
        }
        const page = await context.newPage()
        await page.goto(`${app.url}/threads/${id}`)
        const mark = page.locator('.tt-system-failed')
        await mark.waitFor()
        assert.ok((await mark.innerText()).includes(fixture.summary))
        assert.ok((await mark.innerText()).includes(fixture.note))
        assert.equal(await mark.locator('.tt-failed-retry').count(), Number(fixture.retryable))
        await page.evaluate(() => document.fonts.ready)
        await mark.scrollIntoViewIfNeeded()
        const name = `${fixture.kind}-${phone ? 'phone' : 'desktop'}-${mode}`
        if (out) await page.screenshot({ path: path.join(out, `${name}.png`) })
        console.log(`PASS ${name}`)
      } finally {
        await context.close()
        await app.close()
      }
    }
  }
} finally {
  await browser.close()
}
