import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.FIRST_PAINT_EVIDENCE
if (out) await mkdir(out, { recursive: true })
const app = await oneProductFixture()
const browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
try {
  for (const width of [390, 1440]) for (const mode of ['light', 'dark']) {
    const phone = width === 390
    const appearance = { theme: 'latte', mode, size: 100, options: {} }
    app.routes['GET /v1/settings/appearance'] = (_, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ phone: appearance, desktop: appearance }))
    }
    const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 },
      colorScheme: mode, isMobile: phone, hasTouch: phone, serviceWorkers: 'block' })
    const moduleGate = Promise.withResolvers()
    try {
      let requests = 0
      const list = '/api/threads?archived=1'
      page.on('request', req => { if (req.url() === app.url + list) requests++ })
      await page.route('**/app.js', async route => { await moduleGate.promise; await route.continue() })
      const response = page.waitForResponse(res => res.url() === app.url + list)
      await page.goto(app.url, { waitUntil: 'commit' })
      assert.equal((await response).status(), 200, 'chat rows arrive while the main module is held')
      moduleGate.resolve()
      await page.locator('.tt-row').first().waitFor()
      assert.equal(requests, 1, 'the application consumes the preloaded response')
      await page.evaluate(() => document.fonts.ready)
      if (out) await page.screenshot({ path: path.join(out, `chats-${phone ? 'phone' : 'desktop'}-${mode}.png`) })
      await page.goto(`${app.url}/?threads=fixture`)
      await page.locator('.tt-row').first().waitFor()
      assert.equal(requests, 1, 'sample-data mode does not fetch the runtime list')
      console.log(`PASS cold Chats preload ${width} ${mode}`)
    } finally { moduleGate.resolve(); await page.close() }
  }
} finally {
  await browser.close()
  await app.close()
}
