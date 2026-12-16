import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'

import { matchesIfNoneMatch, strongEtag, createStatic } from '../src/static.js'
import http from 'node:http'
import { once } from 'node:events'
import { fakeBroker, appAgainst, closing, shut } from './harness.js'

test('matchesIfNoneMatch implements RFC 9110 weak comparison including Caddy W/ tags', () => {
  const etag = strongEtag('hello world')
  assert.match(etag, /^"[0-9a-f]{32}"$/, 'strong quoted hex ETag')
  assert.equal(matchesIfNoneMatch(etag, etag), true)
  assert.equal(matchesIfNoneMatch(`W/${etag}`, etag), true, 'matches weak tag from compressing proxy')
  assert.equal(matchesIfNoneMatch(`"other", W/${etag}, "third"`, etag), true)
  assert.equal(matchesIfNoneMatch('*', etag), true)
  assert.equal(matchesIfNoneMatch('"different"', etag), false)
  assert.equal(matchesIfNoneMatch('', etag), false)
  assert.equal(matchesIfNoneMatch(undefined, etag), false)
})

test('core static files emit strong content-hash ETags, revalidate with 304, and immediately reflect edits', async (t) => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'loam-static-test-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  await writeFile(path.join(dir, 'index.html'), '<!doctype html><title>v1</title>\n')
  await writeFile(path.join(dir, 'app.js'), 'export const version = 1\n')
  await writeFile(path.join(dir, 'manifest.webmanifest'), '{"name":"Loam"}\n')

  const broker = await fakeBroker()
  const app = await appAgainst(broker, {}, { publicDir: dir })
  t.after(closing(broker, app))

  // First GET returns 200 with strong ETag + Cache-Control: no-cache.
  const first = await fetch(`${app.url}/app.js`)
  assert.equal(first.status, 200)
  assert.equal(first.headers.get('cache-control'), 'no-cache')
  const etag1 = first.headers.get('etag')
  assert.equal(etag1, strongEtag('export const version = 1\n'))
  assert.equal(await first.text(), 'export const version = 1\n')

  // Repeat GET with exact ETag returns 304 Not Modified with empty body.
  const second = await fetch(`${app.url}/app.js`, { headers: { 'if-none-match': etag1 } })
  assert.equal(second.status, 304)
  assert.equal(second.headers.get('etag'), etag1)
  assert.equal(second.headers.get('cache-control'), 'no-cache')
  assert.equal(await second.text(), '')

  // Repeat GET with Caddy-weakened W/ ETag also returns 304 Not Modified.
  const weak = await fetch(`${app.url}/app.js`, { headers: { 'if-none-match': `W/${etag1}` } })
  assert.equal(weak.status, 304)
  assert.equal(weak.headers.get('etag'), etag1)
  assert.equal(await weak.text(), '')

  // HEAD honors 304 when matching and 200 with ETag when not.
  const head304 = await fetch(`${app.url}/app.js`, { method: 'HEAD', headers: { 'if-none-match': etag1 } })
  assert.equal(head304.status, 304)
  const head200 = await fetch(`${app.url}/app.js`, { method: 'HEAD' })
  assert.equal(head200.status, 200)
  assert.equal(head200.headers.get('etag'), etag1)

  // Updating a file produces a new ETag and returns 200 with the new body even
  // when the browser sends the old If-None-Match (no hard refresh needed).
  await new Promise((r) => setTimeout(r, 15))
  await writeFile(path.join(dir, 'app.js'), 'export const version = 2 // release\n')
  const updated = await fetch(`${app.url}/app.js`, { headers: { 'if-none-match': etag1 } })
  assert.equal(updated.status, 200)
  assert.equal(updated.headers.get('cache-control'), 'no-cache')
  const etag2 = updated.headers.get('etag')
  assert.notEqual(etag2, etag1)
  assert.equal(etag2, strongEtag('export const version = 2 // release\n'))
  assert.equal(await updated.text(), 'export const version = 2 // release\n')

  // Subsequent request with the new ETag revalidates cleanly to 304.
  const third = await fetch(`${app.url}/app.js`, { headers: { 'if-none-match': etag2 } })
  assert.equal(third.status, 304)
})

test('createStatic hashes each file once per stat stamp, coalescing concurrent misses', async (t) => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'loam-static-hash-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const target = path.join(dir, 'bundle.js')
  await writeFile(target, 'console.log(1)\n')

  let hashCalls = 0
  const serve = createStatic(dir, {
    hash: async (file) => {
      hashCalls++
      await new Promise((r) => setTimeout(r, 25))
      return strongEtag(`${file}:${hashCalls}`)
    },
  })
  const server = http.createServer(async (req, res) => {
    const ok = await serve(req, res, new URL(req.url, 'http://placeholder').pathname)
    if (!ok) { res.writeHead(404); res.end() }
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => shut(server))
  const url = `http://127.0.0.1:${server.address().port}/bundle.js`

  // Three concurrent cold requests hash the file exactly once.
  const [r1, r2, r3] = await Promise.all([fetch(url), fetch(url), fetch(url)])
  assert.equal(r1.status, 200)
  assert.equal(r2.status, 200)
  assert.equal(r3.status, 200)
  assert.equal(hashCalls, 1)
  const etag = r1.headers.get('etag')

  // Subsequent 304s and 200s reuse the memoized ETag without re-hashing.
  const r4 = await fetch(url, { headers: { 'if-none-match': etag } })
  const r5 = await fetch(url)
  assert.equal(r4.status, 304)
  assert.equal(r5.status, 200)
  assert.equal(hashCalls, 1)

  // Modifying the file invalidates the stat stamp and hashes once more.
  await new Promise((r) => setTimeout(r, 15))
  await writeFile(target, 'console.log(2) // changed\n')
  const r6 = await fetch(url, { headers: { 'if-none-match': etag } })
  assert.equal(r6.status, 200)
  assert.notEqual(r6.headers.get('etag'), etag)
  assert.equal(hashCalls, 2)
})

test('concurrent appearance-state.js, themes.css and manifest.webmanifest coalesce one /v1/plugins call without caching past flight', async (t) => {
  let pluginCalls = 0
  let releaseGate = null
  const firstArrived = Promise.withResolvers()
  const broker = await fakeBroker({
    'GET /v1/plugins': async (req, res) => {
      pluginCalls++
      if (pluginCalls === 1) {
        firstArrived.resolve()
        await new Promise((r) => { releaseGate = r })
      }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ plugins: [] }))
    },
    'GET /v1/settings/appearance': (req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ phone: { mode: 'light', theme: 'latte' }, desktop: { mode: 'light', theme: 'latte' } }))
    },
    'GET /v1/settings/composer': (req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ send_key: 'enter' }))
    },
    'GET /v1/agents': (req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ agents: [] }))
    },
  })
  const app = await appAgainst(broker)
  t.after(closing(broker, app))

  // Fire all three concurrent launch requests at once.
  const reqs = Promise.all([
    fetch(`${app.url}/appearance-state.js`),
    fetch(`${app.url}/themes.css`),
    fetch(`${app.url}/manifest.webmanifest`),
  ])
  await firstArrived.promise
  // Give the other two requests a moment to join the in-flight promise.
  await new Promise((r) => setTimeout(r, 30))
  assert.equal(pluginCalls, 1, 'all three concurrent requests share one in-flight GET /v1/plugins')
  releaseGate()

  const [stateRes, themesRes, manifestRes] = await reqs
  assert.equal(stateRes.status, 200)
  assert.equal(themesRes.status, 200)
  assert.equal(manifestRes.status, 200)
  assert.equal(pluginCalls, 1)

  // /themes.css and /manifest.webmanifest also support 304 revalidation.
  const themesEtag = themesRes.headers.get('etag')
  const manifestEtag = manifestRes.headers.get('etag')
  assert.ok(themesEtag && manifestEtag)

  // After the flight finishes, a new request makes a fresh /v1/plugins call (no time-based cache).
  const themes304 = await fetch(`${app.url}/themes.css`, { headers: { 'if-none-match': themesEtag } })
  assert.equal(themes304.status, 304)
  assert.equal(pluginCalls, 2, 'no cross-request cache after in-flight request settles')
})
