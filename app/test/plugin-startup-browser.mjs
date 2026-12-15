import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.PLUGIN_STARTUP_EVIDENCE
if (out) await mkdir(out, { recursive: true })
const browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
const app = await oneProductFixture()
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
    const pluginGate = Promise.withResolvers()
    try {
      const catalog = Promise.withResolvers()
      await page.route('**/api/plugins', async route => {
        catalog.resolve(await page.locator('.tt-row').count())
        await pluginGate.promise
        await route.fulfill({ json: { plugins: [] } })
      })
      const seen = page.waitForRequest('**/api/plugins')
      await page.goto(app.url, { waitUntil: 'domcontentloaded' })
      await seen
      assert.ok(await catalog.promise, 'the list is drawn when the plugin catalog starts')
      await page.evaluate(() => document.fonts.ready)
      if (out) await page.screenshot({ path: path.join(out, `chats-${phone ? 'phone' : 'desktop'}-${mode}.png`) })
      const loaded = page.waitForResponse('**/api/plugins')
      pluginGate.resolve()
      assert.equal((await loaded).status(), 200)
      console.log(`PASS plugin startup ${width} ${mode}`)
    } finally { pluginGate.resolve(); await page.close() }
  }
  const deepLink = await browser.newPage({ serviceWorkers: 'block' })
  const providersGate = Promise.withResolvers()
  try {
    await deepLink.route('**/api/providers', async route => {
      await providersGate.promise
      await route.continue()
    })
    const catalog = deepLink.waitForRequest('**/api/plugins')
    await deepLink.goto(`${app.url}/threads/small-details`, { waitUntil: 'domcontentloaded' })
    await catalog
    providersGate.resolve()
    await deepLink.locator('#draft').waitFor()
    console.log('PASS explicit chat starts the catalog without waiting for providers')
  } finally { providersGate.resolve(); await deepLink.close() }
  const slow = await browser.newPage({ serviceWorkers: 'block' })
  const listingGate = Promise.withResolvers()
  try {
    await slow.route('**/api/threads?archived=1', async route => {
      await listingGate.promise
      await route.continue()
    })
    const catalog = slow.waitForRequest('**/api/plugins', { timeout: 6000 })
    await slow.goto(app.url, { waitUntil: 'domcontentloaded' })
    await catalog
    assert.equal(await slow.locator('.tt-row').count(), 0, 'plugins start even with the listing still held')
    listingGate.resolve()
    await slow.locator('.tt-row').first().waitFor()
    console.log('PASS slow Chats listing does not hold the catalog')
  } finally { listingGate.resolve(); await slow.close() }
} finally {
  await browser.close()
  await app.close()
}
