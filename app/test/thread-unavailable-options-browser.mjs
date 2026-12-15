// Synthetic catalog and thread; set LOAM_PLAYWRIGHT and LOAM_CHROME.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.PICKER_EVIDENCE
if (out) await mkdir(out, { recursive: true })
const browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
try {
  for (const width of [390, 1440]) for (const mode of ['light', 'dark']) {
    const app = await oneProductFixture()
    const phone = width === 390
    const context = await browser.newContext({
      viewport: { width, height: phone ? 844 : 900 }, colorScheme: mode,
      isMobile: phone, hasTouch: phone, serviceWorkers: 'block', reducedMotion: 'reduce',
    })
    try {
      const id = 'small-details'
      await app.f.api('PATCH', `/threads/${id}`, { model: { quill: 'retired-model' }, effort: { quill: 'retired-level' } })
      app.f.providers.push({ id: 'opencode', name: 'OpenCode', connected: false })
      const appearance = { theme: 'latte', mode, size: 100, options: {} }
      app.routes['GET /v1/settings/appearance'] = (_, res) => {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ phone: appearance, desktop: appearance }))
      }
      const page = await context.newPage()
      await page.goto(`${app.url}/threads/${id}`)
      await page.getByRole('button', { name: 'Providers & models', exact: true }).click()
      const dialog = page.getByRole('dialog', { name: 'Providers & models' })
      for (const [label, value, reason] of [
        ['Provider', 'opencode', 'Not connected'],
        ['Model', 'retired-model', 'Saved model · not offered now'],
        ['Thinking', 'retired-level', 'Saved level · not offered now'],
      ]) {
        const trigger = dialog.getByRole('button', { name: `${label} for Quill`, exact: true })
        await trigger.click()
        const list = dialog.getByRole('listbox')
        const option = list.locator(`[data-value="${value}"]`)
        await option.waitFor()
        assert.equal(await option.isDisabled(), true)
        assert.match(await option.innerText(), new RegExp(reason))
        if (label !== 'Provider') assert.equal(await option.getAttribute('aria-selected'), 'true')
        if (label === 'Model') assert.equal(await list.locator('[data-value="swift"]').isEnabled(), true)
        assert.notEqual(await option.evaluate(node => document.activeElement === node), true)
        await page.evaluate(() => document.fonts.ready)
        await option.scrollIntoViewIfNeeded()
        if (out) await page.screenshot({ path: path.join(out, `${label.toLowerCase()}-${phone ? 'phone' : 'desktop'}-${mode}.png`), animations: 'disabled' })
        await page.keyboard.press('Escape')
        await list.waitFor({ state: 'hidden' })
      }
      console.log(`PASS unavailable options ${width} ${mode}`)
    } finally {
      await context.close()
      await app.close()
    }
  }
} finally {
  await browser.close()
}
