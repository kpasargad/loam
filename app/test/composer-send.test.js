import test from 'node:test'
import assert from 'node:assert/strict'
import { oneProductFixture } from './one-product-fixture.mjs'
import { until } from './harness.js'

for (const [width, phone] of [[1440, false], [390, true]]) test(`Send with the mention picker open at ${width}px`, {
  skip: !process.env.LOAM_PLAYWRIGHT, timeout: 30000,
}, async t => {
  const { chromium } = await import(process.env.LOAM_PLAYWRIGHT)
  const app = await oneProductFixture()
  const path = '/v1/threads/a-quieter-week/messages'
  const accept = app.routes[`POST ${path}`]
  const failed = Promise.withResolvers()
  let refuse = true
  app.routes[`POST ${path}`] = async (req, res, ...args) => {
    if (!refuse) return accept(req, res, ...args)
    await failed.promise
    res.writeHead(503, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ error: 'Fixture refused the send.' }))
  }
  const messages = () => app.broker.seen.filter(r => r.method === 'POST' && r.path === path).map(r => JSON.parse(r.body).text)
  let browser
  t.after(async () => { failed.resolve(); await browser?.close(); await app.close() })
  browser = await chromium.launch({ executablePath: process.env.LOAM_CHROME, args: ['--no-sandbox'] })
  const page = await browser.newPage({ viewport: { width, height: 900 }, hasTouch: phone, isMobile: phone,
    serviceWorkers: 'block', reducedMotion: 'reduce' })
  page.setDefaultTimeout(5000)
  await page.route('**/*', route => new URL(route.request().url()).origin === app.url ? route.continue() : route.abort())
  await page.goto(`${app.url}/threads/a-quieter-week`)
  const draft = page.locator('#draft')
  const picker = page.getByRole('listbox', { name: 'Mention an agent' })
  const send = page.getByRole('button', { name: 'Send', exact: true })
  const pressSend = () => phone ? send.tap() : send.click()
  const text = 'Could you review this, @scout'
  await draft.fill(text)
  await picker.waitFor()
  assert.equal(await draft.evaluate(node => node === document.activeElement), true)

  await pressSend()
  await picker.waitFor({ state: 'hidden' })
  await until(() => messages().length > 0, { timeout: 3000 }).catch(() => assert.fail('The first Send gesture did not submit the draft'))
  await page.locator('.composer .roundsend:disabled').waitFor()
  const { x, y, width: w, height: h } = await send.boundingBox()
  // Try the same control again while the first request is still outstanding.
  if (phone) await page.touchscreen.tap(x + w / 2, y + h / 2)
  else await page.mouse.click(x + w / 2, y + h / 2)
  failed.resolve()
  await page.getByText(/Your message is still here/).waitFor()
  assert.deepEqual(messages(), [text])
  assert.equal(await draft.textContent(), text)

  // A refusal leaves the draft ready for an explicit retry.
  refuse = false
  await pressSend()
  await page.getByRole('log').getByText(text, { exact: true }).waitFor()
  await page.waitForFunction(() => document.querySelector('#draft').value === '')
  assert.deepEqual(messages(), [text, text])

  // Escape keeps focus in the draft, where the send chord still works.
  const keyboardText = 'A follow-up for @scout'
  await draft.fill(keyboardText)
  await picker.waitFor()
  await draft.press('Escape')
  await picker.waitFor({ state: 'hidden' })
  assert.equal(await draft.evaluate(node => node === document.activeElement), true)
  await page.keyboard.press('Control+Enter')
  await page.waitForFunction(() => document.querySelector('#draft').value === '')
  assert.deepEqual(messages(), [text, text, keyboardText])
})
