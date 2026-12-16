import test from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import { readFile } from 'node:fs/promises'
import {
  sanitizeUrlPath,
  classifyResource,
  cacheStatusOf,
  deviceClass,
  connectionInfo,
  buildLaunchPayload,
  createLaunchTrace,
} from '../public/launch-trace.js'
import { createApp } from '../src/server.js'
import { createBroker } from '../src/broker.js'
import { readConfig } from '../src/config.js'

test('sanitizeUrlPath strips query strings and fragments and marks external origins', () => {
  assert.equal(sanitizeUrlPath('https://app.example/api/files/read?path=Secret.md#top', 'https://app.example'), '/api/files/read')
  assert.equal(sanitizeUrlPath('/api/threads/t-123?seen=0', 'https://app.example'), '/api/threads/t-123')
  assert.equal(sanitizeUrlPath('https://other.example/font.woff2?key=abc', 'https://app.example'), 'external:other.example/font.woff2')
})

test('classifyResource categorizes api, plugin files, scripts, css, fonts, and images', () => {
  assert.equal(classifyResource('/api/threads', 'fetch'), 'api')
  assert.equal(classifyResource('/api/plugins/comments/files/page/main.js', 'script'), 'plugin')
  assert.equal(classifyResource('/app.js', 'script'), 'script')
  assert.equal(classifyResource('/themes.css', 'link'), 'css')
  assert.equal(classifyResource('/fonts/figtree.woff2', 'css'), 'font')
  assert.equal(classifyResource('/icon.svg', 'img'), 'img')
})

test('cacheStatusOf distinguishes browser cache hit, 304 revalidated, network miss, and unknown', () => {
  assert.deepEqual(cacheStatusOf({ deliveryType: 'cache', transferSize: 0, decodedBodySize: 1200 }), { cached: true, cache: 'hit' })
  assert.deepEqual(cacheStatusOf({ transferSize: 0, decodedBodySize: 1200, encodedBodySize: 800 }), { cached: true, cache: 'hit' })
  assert.deepEqual(cacheStatusOf({ responseStatus: 304, transferSize: 220, decodedBodySize: 12000 }), { cached: false, cache: 'revalidated' })
  assert.deepEqual(cacheStatusOf({ deliveryType: 'cache', responseStatus: 200, transferSize: 300, encodedBodySize: 12000, decodedBodySize: 12000 }), { cached: false, cache: 'revalidated' })
  assert.deepEqual(cacheStatusOf({ responseStatus: 200, transferSize: 4500, decodedBodySize: 9000 }), { cached: false, cache: 'miss' })
  assert.deepEqual(cacheStatusOf({ transferSize: 0, decodedBodySize: 0, encodedBodySize: 0 }), { cached: false, cache: 'unknown' })
})

test('deviceClass and connectionInfo read browser hints safely', () => {
  assert.equal(deviceClass({ documentElement: { dataset: { deviceKind: 'phone' } } }, { innerWidth: 1440 }), 'phone')
  assert.equal(deviceClass({ documentElement: { dataset: { deviceKind: 'desktop' } } }, { innerWidth: 390 }), 'phone')
  assert.equal(deviceClass({ documentElement: { dataset: { deviceKind: 'desktop' } } }, { innerWidth: 1440 }), 'desktop')
  assert.deepEqual(connectionInfo({ connection: { effectiveType: '4g', type: 'wifi', rtt: 50, downlink: 10, saveData: false } }), {
    effective_type: '4g',
    type: 'wifi',
    rtt_ms: 50,
    downlink_mbps: 10,
    save_data: false,
  })
  assert.equal(connectionInfo({}), null)
})

test('createLaunchTrace records marks once, tracks in-flight APIs, and beacons once on tappable', async () => {
  let now = 100
  const beacons = []
  const perf = {
    now: () => now,
    getEntriesByType: (type) => {
      if (type === 'navigation') {
        return [{
          type: 'navigate',
          nextHopProtocol: 'h2',
          startTime: 0,
          redirectStart: 0,
          redirectEnd: 0,
          domainLookupStart: 2,
          domainLookupEnd: 8,
          connectStart: 8,
          connectEnd: 20,
          secureConnectionStart: 12,
          responseStart: 40,
          responseEnd: 48,
          domInteractive: 90,
          domContentLoadedEventEnd: 110,
          loadEventEnd: 0,
          transferSize: 1800,
          decodedBodySize: 3200,
        }]
      }
      if (type === 'paint') return [{ name: 'first-contentful-paint', startTime: 95 }]
      if (type === 'resource') {
        return [
          { name: 'https://loam.test/api/threads?archived=1', initiatorType: 'fetch', startTime: 105, duration: 200, transferSize: 5000, decodedBodySize: 18000, responseStatus: 200 },
          { name: 'https://loam.test/api/launches', initiatorType: 'beacon', startTime: 350, duration: 10, transferSize: 200, decodedBodySize: 0 },
        ]
      }
      return []
    },
  }
  const win = { location: { origin: 'https://loam.test', pathname: '/' }, innerWidth: 390, innerHeight: 844, devicePixelRatio: 2 }
  const doc = { documentElement: { dataset: { deviceKind: 'phone' } } }
  const nav = { connection: { effectiveType: '4g', rtt: 50 } }

  const trace = createLaunchTrace({
    endpoint: '/api/launches',
    timeoutMs: 0,
    perf,
    win,
    doc,
    nav,
    raf: (cb) => cb(),
    setTimeoutFn: (cb) => { cb(); return 1 },
    clearTimeoutFn: () => {},
    sendBeacon: (url, blob) => { beacons.push({ url, blob }); return true },
  })

  trace.mark('script_start')
  now = 120
  trace.mark('script_start') // ignored duplicate
  trace.mark('first_screen_drawn')
  const doneThreads = trace.trackApiStart('/api/threads?archived=1')
  const doneProviders = trace.trackApiStart('/api/providers')
  now = 305
  doneThreads()
  trace.mark('making_room_gone')
  trace.mark('chat_list_shown')
  now = 320
  trace.scheduleTappable({ screen: 'chats', appVersion: '0.2.99' })
  // Second flush is ignored.
  assert.equal(trace.flush('timeout_60s'), false)
  doneProviders()

  assert.equal(beacons.length, 1)
  assert.equal(beacons[0].url, '/api/launches')
  const sent = JSON.parse(await beacons[0].blob.text())
  assert.equal(sent.reason, 'tappable')
  assert.equal(sent.device, 'phone')
  assert.equal(sent.screen, 'chats')
  assert.equal(sent.marks.script_start_ms, 100)
  assert.equal(sent.marks.first_screen_drawn_ms, 120)
  assert.equal(sent.marks.making_room_gone_ms, 305)
  assert.equal(sent.marks.chat_list_shown_ms, 305)
  assert.equal(sent.marks.list_tappable_ms, 320)
  assert.deepEqual(sent.resources.map((r) => r.name), ['/api/threads'])
  assert.deepEqual(sent.in_flight, [{ name: '/api/providers', start_ms: 120, elapsed_ms: 200 }])
})

test('createLaunchTrace falls back to keepalive fetch when sendBeacon fails and fires on timeout', () => {
  const fetches = []
  let scheduledTimeout = null
  const trace = createLaunchTrace({
    endpoint: '/api/launches',
    timeoutMs: 60_000,
    perf: { now: () => 50, getEntriesByType: () => [] },
    win: { location: { origin: 'https://loam.test', pathname: '/' }, innerWidth: 1440, innerHeight: 900 },
    doc: { documentElement: { dataset: { deviceKind: 'desktop' } } },
    nav: {},
    setTimeoutFn: (cb, ms) => { scheduledTimeout = { cb, ms }; return 42 },
    clearTimeoutFn: () => {},
    sendBeacon: () => false,
    fetchFn: (url, opts) => { fetches.push({ url, opts }); return Promise.resolve({ ok: true }) },
  })
  assert.equal(scheduledTimeout.ms, 60_000)
  scheduledTimeout.cb()
  assert.equal(trace.sent, true)
  assert.equal(fetches.length, 1)
  assert.equal(fetches[0].url, '/api/launches')
  assert.equal(fetches[0].opts.keepalive, true)
  assert.equal(JSON.parse(fetches[0].opts.body).reason, 'timeout_60s')
})

test('buildLaunchPayload trims huge resource lists under beacon budget while keeping APIs', () => {
  const many = []
  for (let i = 0; i < 600; i++) {
    many.push({
      name: `https://loam.test/static/module-with-a-reasonably-long-name-${i}.js`,
      initiatorType: 'script',
      startTime: 10 + i * 0.5,
      duration: 5,
      transferSize: 0,
      decodedBodySize: 4000,
    })
  }
  many.push({
    name: 'https://loam.test/api/threads',
    initiatorType: 'fetch',
    startTime: 50,
    duration: 900,
    transferSize: 20000,
    decodedBodySize: 80000,
    responseStatus: 200,
  })
  const trace = createLaunchTrace({
    timeoutMs: 0,
    perf: { now: () => 1000, getEntriesByType: (t) => (t === 'resource' ? many : []) },
    win: { location: { origin: 'https://loam.test', pathname: '/' }, innerWidth: 1440, innerHeight: 900 },
    doc: { documentElement: { dataset: { deviceKind: 'desktop' } } },
    nav: {},
    sendBeacon: () => false,
    fetchFn: (url, opts) => { captured = opts.body; return Promise.resolve({ ok: true }) },
  })
  let captured = ''
  trace.flush('tappable')
  assert.ok(captured.length <= 56 * 1024, `expected <= 56KB, got ${captured.length}`)
  const parsed = JSON.parse(captured)
  assert.equal(parsed.resources_total, 601)
  assert.ok(parsed.resources_dropped > 0)
  assert.ok(parsed.resources.some((r) => r.name === '/api/threads'))
})

test('POST /api/launches relays to broker /v1/launches and returns 204 even when broker answers 404', async (t) => {
  const received = []
  let brokerStatus = 201
  const fakeBroker = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      if (req.url === '/v1/launches' && req.method === 'POST') {
        received.push(JSON.parse(Buffer.concat(chunks).toString('utf8')))
        res.writeHead(brokerStatus, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ ok: brokerStatus === 201 }))
        return
      }
      res.writeHead(404, { 'content-type': 'application/json' })
      res.end('{"error":"not found"}')
    })
  })
  await new Promise((resolve) => fakeBroker.listen(0, '127.0.0.1', resolve))
  const brokerPort = fakeBroker.address().port

  const config = readConfig({ BROKER_URL: `http://127.0.0.1:${brokerPort}`, BROKER_TOKEN: 'test-token' })
  const { server: appServer } = createApp({
    config,
    broker: createBroker(config),
    publicDir: new URL('../public', import.meta.url).pathname,
  })
  await new Promise((resolve) => appServer.listen(0, '127.0.0.1', resolve))
  const appPort = appServer.address().port
  t.after(() => {
    appServer.closeAllConnections?.(); appServer.close()
    fakeBroker.closeAllConnections?.(); fakeBroker.close()
  })

  const r1 = await fetch(`http://127.0.0.1:${appPort}/api/launches`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ v: 1, reason: 'tappable', device: 'desktop', marks: { list_tappable_ms: 420 } }),
  })
  assert.equal(r1.status, 204)
  assert.equal(received.length, 1)
  assert.equal(received[0].marks.list_tappable_ms, 420)

  brokerStatus = 404
  const r2 = await fetch(`http://127.0.0.1:${appPort}/api/launches`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ v: 1, reason: 'tappable', device: 'phone' }),
  })
  assert.equal(r2.status, 204)
})

test('startup does not block returning owners on loadProviders', async () => {
  const src = await readFile(new URL('../public/app.js', import.meta.url), 'utf8')
  assert.doesNotMatch(src, /await\s+Promise\.all\(\s*\[\s*listing\s*,\s*loadProviders\(\)\s*\]\s*\)/)
  assert.match(src, /const providersLoading = loadProviders\(\)[\s\S]*await listing[\s\S]*if \(untouchedHello\(record\)\)\s*\{\s*await providersLoading/)
})
