import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.STYLE_CACHE_EVIDENCE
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
    const context = await browser.newContext({ viewport: { width, height: phone ? 844 : 900 },
      colorScheme: mode, isMobile: phone, hasTouch: phone })
    try {
      const page = await context.newPage()
      await page.goto(`${app.url}/?threads=fixture`)
      await page.waitForFunction(() => Boolean(navigator.serviceWorker.controller))
      const paths = await page.evaluate(async () => {
        const sheet = document.querySelector('link[rel=stylesheet][href$="fonts.css"]').getAttribute('href')
        const css = await (await fetch(sheet)).text()
        const font = css.match(/url\(([^)]+\.woff2)\)/)[1]
        await (await fetch(font)).arrayBuffer()
        const names = await caches.keys()
        const cache = await caches.open(names.find(name => name.startsWith('loam-styles:')))
        return { sheet, font, cached: (await cache.keys()).map(req => new URL(req.url).pathname) }
      })
      assert.ok(paths.cached.includes(paths.sheet) && paths.cached.includes(paths.font))
      assert.ok(paths.cached.every(name => /^\/static\/styles\/.+\.(css|woff2)$/.test(name)))
      await context.setOffline(true)
      const answers = await page.evaluate(paths => Promise.all(paths.map(url => fetch(url, { cache: 'no-store' })
        .then(r => r.status, () => 'offline'))), [paths.sheet, paths.font, '/api/threads?archived=1', '/', '/app.js'])
      assert.deepEqual(answers, [200, 200, 'offline', 'offline', 'offline'])
      await context.setOffline(false)
      await page.locator('.tt-row').first().waitFor()
      await page.evaluate(() => document.fonts.ready)
      if (out) await page.screenshot({ path: path.join(out, `chats-${phone ? 'phone' : 'desktop'}-${mode}.png`) })
      console.log(`PASS versioned style cache ${width} ${mode}`)
    } finally { await context.close() }
  }
} finally {
  await browser.close()
  await app.close()
}
