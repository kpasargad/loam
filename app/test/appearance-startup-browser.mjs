import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.APPEARANCE_EVIDENCE
if (out) await mkdir(out, { recursive: true })
const browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
const app = await oneProductFixture()
const json = (res, data) => { res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify(data)) }
const theme = 'example'
app.routes['GET /v1/plugins'] = (_, res) => json(res, { plugins: [
  { id: theme, name: 'Example', kind: ['theme'], author: 'Fixture', api: 0, version: '1.0.0', effective: true, layer: 'local' },
] })
app.routes[`GET /v1/plugins/${theme}/files/theme.css`] = (_, res) => {
  res.writeHead(200, { 'content-type': 'text/css' })
  res.end(':root[data-look="example"] { --radius-md: 17px; }')
}
try {
  for (const width of [390, 1440]) for (const mode of ['light', 'dark']) {
    const phone = width === 390
    const appearance = { theme, mode, size: 100, options: {} }
    app.routes['GET /v1/settings/appearance'] = (_, res) => json(res, { phone: appearance, desktop: appearance })
    const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 },
      colorScheme: mode, isMobile: phone, hasTouch: phone, serviceWorkers: 'block' })
    const fontGate = Promise.withResolvers()
    try {
      const fontPath = `**/theme-fonts/${theme}.css`
      await page.route(fontPath, async route => {
        await fontGate.promise
        await route.fulfill({ contentType: 'text/css', body: '' })
      })
      const requested = page.waitForRequest(fontPath)
      await page.goto(`${app.url}/?threads=fixture`, { waitUntil: 'commit' })
      await requested
      await page.waitForFunction(() => performance.getEntriesByName('first-contentful-paint').length > 0)
      await page.locator('.tt-row').first().waitFor()
      const look = await page.locator('html').evaluate(node => [node.dataset.look, node.dataset.theme])
      assert.deepEqual(look, [theme, mode], 'saved colors are active while the optional font is still pending')
      if (out) await page.screenshot({ path: path.join(out, `chats-${phone ? 'phone' : 'desktop'}-${mode}.png`) })
      const loaded = page.waitForResponse(fontPath)
      fontGate.resolve()
      assert.equal((await loaded).status(), 200)
      console.log(`PASS appearance first paint ${width} ${mode}`)
    } finally { fontGate.resolve(); await page.close() }
  }
} finally {
  await browser.close()
  await app.close()
}
