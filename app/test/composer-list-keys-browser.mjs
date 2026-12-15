// Real selection and keyboard input on a synthetic chat.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { oneProductFixture } from './one-product-fixture.mjs'

const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const out = process.env.LIST_EVIDENCE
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
    const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, colorScheme: mode,
      isMobile: phone, hasTouch: phone, serviceWorkers: 'block', reducedMotion: 'reduce' })
    try {
      await page.goto(`${app.url}/threads/small-details`)
      const draft = page.locator('#draft')
      await draft.waitFor()
      const value = () => draft.evaluate(node => node.value)
      const caretAtEnd = (text) => draft.evaluate((node, text) => {
        node.value = text
        node.focus()
        const range = document.createRange()
        range.selectNodeContents(node)
        range.collapse(false)
        getSelection().removeAllRanges()
        getSelection().addRange(range)
      }, text)
      for (const [first, second, paragraph, direction] of [
        ['First', 'Second', 'After the list', 'ltr'],
        ['سلام', 'دنیا', 'پایان فهرست', 'rtl'],
      ]) {
        await caretAtEnd(`1. **${first}**`)
        await draft.press('Shift+Enter')
        assert.equal(await value(), `1. **${first}**\n2. `)
        await page.keyboard.insertText(second)
        assert.equal(await value(), `1. **${first}**\n2. ${second}`)
        const padding = await draft.locator('ol').evaluate(list => {
          const style = getComputedStyle(list)
          return [style.direction, style.paddingInlineStart, style.paddingInlineEnd]
        })
        assert.deepEqual(padding, [direction, '20px', '0px'])
        await draft.press('Shift+Enter')
        await draft.press('Shift+Enter')
        await page.keyboard.insertText(paragraph)
        assert.equal(await value(), `1. **${first}**\n2. ${second}\n\n${paragraph}`)
        assert.equal(await draft.locator('li').count(), 2)
        assert.equal(await draft.locator(':scope > div').last().innerText(), paragraph)
        await page.evaluate(() => document.fonts.ready)
        if (out) await page.screenshot({ path: path.join(out, `${direction}-${phone ? 'phone' : 'desktop'}-${mode}.png`) })
      }
      console.log(`PASS composer lists ${width} ${mode}`)
    } finally { await page.close() }
  }
} finally {
  await app.close()
  await browser.close()
}
