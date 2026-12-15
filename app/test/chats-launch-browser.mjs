import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.CHATS_LAUNCH_EVIDENCE
if (out) await mkdir(out, { recursive: true })
const browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
const app = await oneProductFixture()
const fixture = `${app.url}/?threads=fixture`

try {
  for (const width of [390, 1440]) for (const mode of ['light', 'dark']) {
    const phone = width === 390
    const context = await browser.newContext({ viewport: { width, height: phone ? 844 : 900 },
      colorScheme: mode, isMobile: phone, hasTouch: phone })
    const first = await context.newPage()
    const gate = Promise.withResolvers()
    try {
      const cold = await first.goto(fixture)
      assert.equal(cold.fromServiceWorker(), false)
      await first.locator('.tt-rows .srow-title').first().waitFor()
      const title = await first.locator('.tt-rows .srow-title').first().textContent()
      await first.waitForFunction(() => navigator.serviceWorker.controller)
      assert.deepEqual(await first.evaluate(async () => {
        const cache = await caches.open('loam-chats-launch')
        return (await cache.keys()).map(request => new URL(request.url).pathname)
      }), ['/chats-launch.html'])
      assert.ok(await first.evaluate(async () => {
        const saved = await caches.match('/chats-launch.html', { cacheName: 'loam-chats-launch' })
        return (await saved.arrayBuffer()).byteLength < 12 * 1024
      }), 'the document includes only the first frame and the live app entry')
      await first.close()

      const warm = await context.newPage()
      const blocked = warm.waitForRequest('**/app.js')
      await warm.route('**/app.js', async route => { await gate.promise; await route.continue() })
      const launch = await warm.goto(fixture, { waitUntil: 'commit' })
      assert.equal(launch.fromServiceWorker(), true)
      await blocked
      const saved = warm.locator('#saved-chats')
      await saved.getByText(title, { exact: true }).waitFor()
      await warm.waitForFunction(() => performance.getEntriesByName('first-contentful-paint').length > 0)
      assert.equal(await warm.locator('#app').evaluate(el => el.inert), true)
      gate.resolve()
      await saved.waitFor({ state: 'detached' })
      await warm.locator('.tt-rows .srow-title').first().waitFor()
      assert.equal(await warm.locator('#app').evaluate(el => el.inert), false)
      await warm.close()

      await context.setOffline(true)
      const offline = await context.newPage()
      const result = await offline.goto(fixture)
      assert.equal(result.fromServiceWorker(), true)
      await offline.locator('#saved-chats').getByText(title, { exact: true }).waitFor()
      assert.match(await offline.locator('#saved-chats p').textContent(), /Offline/)
      assert.equal(await offline.locator('#saved-chats a').isVisible(), false)
      assert.equal(await offline.evaluate(() => location.search), '?threads=fixture')
      if (out) await offline.screenshot({ path: join(out, `chats-${phone ? 'phone' : 'desktop'}-${mode}.png`) })

      await context.setOffline(false)
      await offline.locator('#saved-chats').waitFor({ state: 'detached' })
      console.log(`PASS cold, warm paint before app.js, offline reopen and reconnect (${width}, ${mode})`)
    } finally { gate.resolve(); await context.close() }
  }

  // The real list uses a different snapshot from the design fixture. Hold the
  // broker response and check that the preview survives even after JS loads.
  const page = await browser.newPage()
  await page.goto(app.url)
  const liveRow = page.locator('.tt-rows .srow-title').first()
  await liveRow.waitFor()
  const title = await liveRow.textContent()
  await page.waitForFunction(() => navigator.serviceWorker.controller)
  const listing = Promise.withResolvers()
  try {
    await page.route('**/api/threads?archived=1', async route => { await listing.promise; await route.continue() })
    const requested = page.waitForRequest('**/api/threads?archived=1')
    await page.reload({ waitUntil: 'commit' })
    await requested
    await page.locator('#saved-chats').getByText(title, { exact: true }).waitFor()
    listing.resolve()
    await page.locator('#saved-chats').waitFor({ state: 'detached' })
    const bypass = await page.goto(`${app.url}/?live-chats=1`)
    assert.equal(bypass.fromServiceWorker(), false)
    await liveRow.waitFor()
    await page.evaluate(async () => (await import('/auth.js')).expireAuth())
    await page.getByRole('heading', { name: 'Your session has ended' }).waitFor()
    assert.equal(await page.evaluate(() => localStorage.getItem('loam.chats.titles.v1')), null)
    console.log('PASS saved live titles survive a held list response, direct sign-in bypass and expiry clear')
  } finally { listing.resolve(); await page.close() }
} finally {
  await browser.close()
  await app.close()
}
