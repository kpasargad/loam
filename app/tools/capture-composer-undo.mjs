// Run from app/ with COMPOSER_UNDO_EVIDENCE, COMPOSER_UNDO_BASELINE (a git ref),
// LOAM_PLAYWRIGHT and LOAM_CHROME. Screens use an isolated fixture thread.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { oneProductFixture } from '../test/one-product-fixture.mjs'

const out = process.env.COMPOSER_UNDO_EVIDENCE
const base = process.env.COMPOSER_UNDO_BASELINE
if (!out || !base) throw new Error('Set COMPOSER_UNDO_EVIDENCE and COMPOSER_UNDO_BASELINE')
const oldComposer = execFileSync('git', ['show', `${base}:app/public/compose.js`], { encoding: 'utf8' })
await mkdir(out, { recursive: true })
const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const app = await oneProductFixture()
let browser
try {
  browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
  for (const mode of ['light', 'dark']) {
    const appearance = { theme: 'latte', mode, size: 100, options: {} }
    app.routes['GET /v1/settings/appearance'] = (_req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ phone: appearance, desktop: appearance }))
    }
    for (const width of [390, 1440]) for (const phase of ['before', 'after']) {
      const phone = width === 390
      const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, isMobile: phone,
        hasTouch: phone, colorScheme: mode, serviceWorkers: 'block', reducedMotion: 'reduce' })
      try {
        await page.route('**/*', route => {
          const { origin, pathname } = new URL(route.request().url())
          if (origin !== app.url) return route.abort()
          if (phase === 'before' && pathname === '/compose.js') return route.fulfill({ contentType: 'text/javascript', body: oldComposer })
          return route.continue()
        })
        await page.goto(`${app.url}/threads/a-quieter-week`)
        const draft = page.locator('#draft'), editor = page.locator('#editor-draft')
        const text = 'Review the draft'
        const shot = async (field, surface) => {
          await field.evaluate(el => { el.value = '' })
          await field.fill(text)
          const value = () => field.evaluate(el => el.value.replace(/\u00a0/g, ' '))
          assert.equal(await value(), text)
          await field.evaluate(el => getSelection().collapse(document.createTreeWalker(el, NodeFilter.SHOW_TEXT).nextNode(), 10))
          await field.press('Shift+Enter')
          assert.equal(await value(), 'Review the\n draft')
          await field.press('Control+z')
          if (phase === 'before') assert.notEqual(await value(), text)
          else assert.equal(await value(), text)
          await page.evaluate(() => document.fonts.ready)
          await page.screenshot({ path: join(out, `${surface}-${width}-${mode}-${phase}.jpg`), quality: 80, animations: 'disabled' })
        }
        await shot(draft, 'composer')
        await page.getByRole('button', { name: 'Write this in a bigger window' }).click()
        await shot(editor, 'editor')
        console.log(`Captured composer and editor: ${width}px ${mode} ${phase}`)
      } finally { await page.close() }
    }
  }
} finally { await browser?.close(); await app.close() }
