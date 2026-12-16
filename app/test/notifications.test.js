import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import { fakeBroker, appAgainst, closing } from './harness.js'
import { installDom } from './fakedom.js'
import { text, all, find } from './browser.js'
import {
  isIosDevice,
  isStandaloneDisplay,
  detectDeviceLabel,
  createNotifications,
  urlBase64ToUint8Array,
} from '../public/notifications.js'
import { h } from '../public/ui.js'

const SW_SOURCE = await readFile(new URL('../public/sw.js', import.meta.url), 'utf8')

function loadSw({ clients = [], showNotification = async () => {}, openWindow = async () => {}, fetchImpl = async () => new Response('{}', { status: 200 }) } = {}) {
  const listeners = new Map()
  const sandbox = {
    URL,
    Response,
    Request,
    Headers,
    FormData,
    MessageChannel,
    Uint8Array,
    atob,
    btoa,
    setTimeout,
    clearTimeout,
    crypto: globalThis.crypto,
    fetch: fetchImpl,
    __LOAM_SW_TEST__: true,
    self: {
      location: { origin: 'https://loam.example.com' },
      skipWaiting() {},
      clients: {
        claim() {},
        async matchAll() { return clients },
        openWindow,
      },
      registration: {
        showNotification,
        pushManager: {
          async subscribe() {
            return {
              endpoint: 'https://fcm.googleapis.com/fcm/send/rotated-1',
              toJSON() {
                return {
                  endpoint: 'https://fcm.googleapis.com/fcm/send/rotated-1',
                  keys: { p256dh: 'B' + 'A'.repeat(86), auth: 'A'.repeat(22) },
                }
              },
            }
          },
        },
      },
      addEventListener(type, fn) {
        listeners.set(type, fn)
      },
    },
  }
  sandbox.globalThis = sandbox
  vm.runInNewContext(SW_SOURCE, sandbox)
  return { exports: sandbox.__LOAM_SW_EXPORTS__, listeners }
}

test('sw.js registers push, notificationclick, pushsubscriptionchange without any page cache', () => {
  const { exports, listeners } = loadSw()
  assert.equal(exports.SW_VERSION, 'loam-sw-3')
  assert.ok(listeners.has('fetch'))
  assert.ok(listeners.has('push'))
  assert.ok(listeners.has('notificationclick'))
  assert.ok(listeners.has('pushsubscriptionchange'))
  assert.equal(SW_SOURCE.includes('caches.'), false, 'sw.js must never cache pages or assets')
})

test('sw.js handles Declarative Web Push envelope and calls showNotification with thread tag and renotify', async () => {
  const shown = []
  const { exports } = loadSw({
    clients: [{ url: 'https://loam.example.com/threads/t-other', visibilityState: 'hidden' }],
    async showNotification(title, opts) { shown.push({ title, opts }) },
  })
  const payload = {
    web_push: 8030,
    mutable: true,
    notification: {
      title: 'Ada · Notifications',
      body: 'Ready to check.',
      navigate: 'https://loam.example.com/threads/t-test1234',
      tag: 'loam-thread-t-test1234',
      icon: 'https://loam.example.com/icon-192.png',
      data: {
        url: '/threads/t-test1234',
        thread: 't-test1234',
        file: null,
        agent: 'ada',
        agent_name: 'Ada',
        source: 'auto',
      },
    },
  }
  const result = await exports.handlePush({ data: { json: () => payload } })
  assert.equal(result.suppressed, false)
  assert.equal(shown.length, 1)
  assert.equal(shown[0].title, 'Ada · Notifications')
  assert.equal(shown[0].opts.body, 'Ready to check.')
  assert.equal(shown[0].opts.tag, 'loam-thread-t-test1234')
  assert.equal(shown[0].opts.renotify, true)
  assert.equal(shown[0].opts.data.url, '/threads/t-test1234')
  assert.equal(shown[0].opts.data.thread, 't-test1234')
})

test('sw.js suppresses buzz when a visible client confirms that thread is open in front of the owner', async () => {
  const shown = []
  const visibleClient = {
    url: 'https://loam.example.com/threads/t-test1234',
    visibilityState: 'visible',
    postMessage(msg, ports) {
      assert.equal(msg.type, 'loam:notification-check')
      assert.equal(msg.thread, 't-test1234')
      ports[0].postMessage({ visible: true })
      ports[0].close()
    },
  }
  const { exports } = loadSw({
    clients: [visibleClient],
    async showNotification(title, opts) { shown.push({ title, opts }) },
  })
  const result = await exports.handlePush({
    data: {
      json: () => ({
        web_push: 8030,
        mutable: true,
        notification: {
          title: 'Ada',
          body: 'Still here.',
          navigate: 'https://loam.example.com/threads/t-test1234',
          data: { url: '/threads/t-test1234', thread: 't-test1234' },
        },
      }),
    },
  })
  assert.equal(result.suppressed, true)
  assert.equal(shown.length, 0)
})

test('sw.js shows notification when visible client says thread is NOT visible (e.g. another thread or settings modal)', async () => {
  const shown = []
  const visibleClient = {
    url: 'https://loam.example.com/threads/t-test1234',
    visibilityState: 'visible',
    postMessage(msg, ports) {
      ports[0].postMessage({ visible: false })
      ports[0].close()
    },
  }
  const { exports } = loadSw({
    clients: [visibleClient],
    async showNotification(title, opts) { shown.push({ title, opts }) },
  })
  const result = await exports.handlePush({
    data: {
      json: () => ({
        title: 'Ada',
        body: 'Ping',
        url: '/threads/t-test1234',
        data: { url: '/threads/t-test1234', thread: 't-test1234' },
      }),
    },
  })
  assert.equal(result.suppressed, false)
  assert.equal(shown.length, 1)
})

test('sw.js notificationclick focuses existing window and messages app, or opens new window when none exists', async () => {
  let closed = false
  let focused = false
  const received = []
  const existing = {
    url: 'https://loam.example.com/',
    visibilityState: 'hidden',
    focused: false,
    async focus() { focused = true },
    postMessage(msg, ports) {
      received.push(msg)
      ports[0].postMessage({ handled: true })
      ports[0].close()
    },
  }
  const opened = []
  const sw1 = loadSw({ clients: [existing], openWindow: async (u) => opened.push(u) })
  const res1 = await sw1.exports.handleNotificationClick({
    notification: {
      close() { closed = true },
      data: { url: '/threads/t-test1234', thread: 't-test1234', file: null },
    },
  })
  assert.equal(closed, true)
  assert.equal(focused, true)
  assert.equal(res1.action, 'messaged')
  assert.equal(received[0].type, 'loam:notification-open')
  assert.equal(received[0].thread, 't-test1234')
  assert.equal(opened.length, 0)

  const sw2 = loadSw({ clients: [], openWindow: async (u) => opened.push(u) })
  const res2 = await sw2.exports.handleNotificationClick({
    notification: {
      close() {},
      data: { url: '/files/vault/40_PROJECTS/Loam/notes.md', thread: null, file: '40_PROJECTS/Loam/notes.md' },
    },
  })
  assert.equal(res2.action, 'opened')
  assert.deepEqual(opened, ['https://loam.example.com/files/vault/40_PROJECTS/Loam/notes.md'])

  // Cross-origin URL in notification data is clamped to same-origin '/'.
  const opened3 = []
  const sw3 = loadSw({ clients: [], openWindow: async (u) => opened3.push(u) })
  await sw3.exports.handleNotificationClick({
    notification: { close() {}, data: { url: 'https://evil.example/phish' } },
  })
  assert.deepEqual(opened3, ['https://loam.example.com/'])
})

test('sw.js pushsubscriptionchange posts rotated subscription to same-origin API', async () => {
  const posted = []
  const { exports } = loadSw({
    fetchImpl: async (url, init) => {
      posted.push({ url, init })
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    },
  })
  await exports.handlePushSubscriptionChange({
    oldSubscription: {
      endpoint: 'https://fcm.googleapis.com/fcm/send/old-1',
      options: { applicationServerKey: new Uint8Array([4, 1, 2, 3]) },
    },
  })
  assert.equal(posted.length, 1)
  assert.equal(posted[0].url, '/api/notifications/subscriptions')
  assert.equal(posted[0].init.credentials, 'same-origin')
  const body = JSON.parse(posted[0].init.body)
  assert.equal(body.endpoint, 'https://fcm.googleapis.com/fcm/send/rotated-1')
  assert.equal(body.old_endpoint, 'https://fcm.googleapis.com/fcm/send/old-1')
})

test('iOS Home Screen detection and device labeling work across platforms', () => {
  assert.equal(isIosDevice({ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1' }), true)
  assert.equal(isIosDevice({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', platform: 'MacIntel', maxTouchPoints: 5 }), true)
  assert.equal(isIosDevice({ userAgent: 'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/135.0.0.0 Mobile Safari/537.36' }), false)
  assert.equal(isStandaloneDisplay({ navigator: { standalone: true } }), true)
  assert.equal(isStandaloneDisplay({ navigator: { standalone: false }, matchMedia: () => ({ matches: false }) }), false)
  assert.equal(isStandaloneDisplay({ navigator: {}, matchMedia: (q) => ({ matches: q === '(display-mode: standalone)' }) }), true)

  assert.equal(detectDeviceLabel({ userAgent: 'Mozilla/5.0 (Linux; Android 15; Pixel 9) Chrome/135.0.0.0 Mobile Safari/537.36' }), 'Chrome on Android')
  assert.equal(detectDeviceLabel({ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 Version/18.4 Mobile/15E148 Safari/604.1' }), 'Safari on iPhone')
  assert.equal(detectDeviceLabel({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/135.0.0.0 Safari/537.36' }), 'Chrome on macOS')
  assert.equal(detectDeviceLabel({ userAgent: 'Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0' }), 'Firefox on Linux')
})

test('createNotifications never prompts on load, subscribes on button tap, and renders all states without extra controls', async () => {
  installDom()
  let permissionPrompted = 0
  let unsubscribed = false
  let activeSub = null
  const vapidKey = 'B' + 'A'.repeat(86)
  const serverState = { level: 'everything', vapid_public_key: vapidKey, devices: [] }

  const fakeWin = {
    location: { origin: 'https://loam.example.com' },
    crypto: globalThis.crypto,
    PushManager: function PushManager() {},
    Notification: {
      permission: 'default',
      async requestPermission() {
        permissionPrompted++
        fakeWin.Notification.permission = 'granted'
        return 'granted'
      },
    },
    matchMedia: () => ({ matches: false }),
    navigator: {
      userAgent: 'Mozilla/5.0 (Linux; Android 15; Pixel 9) Chrome/135.0.0.0 Mobile Safari/537.36',
      serviceWorker: {
        async getRegistration() {
          return {
            pushManager: {
              async getSubscription() { return activeSub },
              async subscribe({ userVisibleOnly, applicationServerKey }) {
                assert.equal(userVisibleOnly, true)
                assert.deepEqual(applicationServerKey, urlBase64ToUint8Array(vapidKey))
                activeSub = {
                  endpoint: 'https://fcm.googleapis.com/fcm/send/device-1',
                  async unsubscribe() { unsubscribed = true; activeSub = null; return true },
                  toJSON() {
                    return {
                      endpoint: 'https://fcm.googleapis.com/fcm/send/device-1',
                      keys: { p256dh: vapidKey, auth: 'A'.repeat(22) },
                    }
                  },
                }
                return activeSub
              },
            },
          }
        },
        get ready() { return this.getRegistration() },
      },
    },
  }

  const calls = []
  const api = async (method, path, body) => {
    calls.push({ method, path, body })
    if (method === 'GET' && path === '/settings/notifications') return structuredClone(serverState)
    if (method === 'PATCH' && path === '/settings/notifications') {
      serverState.level = body.level
      return structuredClone(serverState)
    }
    if (method === 'POST' && path === '/notifications/subscriptions') {
      const dev = { id: 'dev-1111222233334444', label: body.label, enabled: true, created_at: '2026-11-29T22:00:00Z', endpoint_hash: 'deadbeef0011223344556677' }
      serverState.devices = [dev]
      return { ok: true, device: dev, ...structuredClone(serverState) }
    }
    if (method === 'PATCH' && path.startsWith('/notifications/devices/')) {
      serverState.devices[0].enabled = body.enabled
      return { ok: true, device: serverState.devices[0], ...structuredClone(serverState) }
    }
    if (method === 'DELETE' && path.startsWith('/notifications/devices/')) {
      serverState.devices = []
      return { ok: true, id: 'dev-1111222233334444', ...structuredClone(serverState) }
    }
    return { ok: true }
  }

  const ctrl = createNotifications({ api, changed() {}, win: fakeWin, storage: null })
  await ctrl.load()
  assert.equal(permissionPrompted, 0, 'load must never prompt for notification permission')

  const head = (t) => h('h2', { text: t })
  const back = () => null
  const renderRoot = () => h('div', {}, ...ctrl.view({ back: false, settingsBack: back, settingsHead: head }))
  const renderText = () => text(renderRoot())

  // State 1: not on
  const tree1 = renderRoot()
  const t1 = text(tree1)
  assert.match(t1, /Turn on for this device/)
  assert.match(t1, /Everything/)
  assert.match(t1, /Every reply or finished update from an agent, plus anything an agent pings you about directly\./)
  assert.match(t1, /Up to my agents/)
  assert.match(t1, /Your agents decide what’s worth a buzz\. Tell them what you want to hear about\./)
  assert.match(t1, /Off/)
  assert.match(t1, /No notifications on any device\./)
  assert.doesNotMatch(t1, /Only what needs me|quiet hours|lock.?screen|preview/i)
  const radios = tree1.querySelectorAll('.notifications-level-opt')
  assert.equal(radios.length, 3)
  assert.equal(radios[0].getAttribute('role'), 'radio')
  assert.equal(radios[0].getAttribute('aria-checked'), 'true')
  assert.equal(radios[1].getAttribute('aria-checked'), 'false')
  assert.equal(radios[2].getAttribute('aria-checked'), 'false')

  // Enable on button tap
  await ctrl.enableThisDevice()
  assert.equal(permissionPrompted, 1)
  assert.equal(ctrl.st.devices.length, 1)
  const t2 = renderText()
  assert.match(t2, /Chrome on Android/)
  assert.match(t2, /This device/)
  assert.doesNotMatch(t2, /Turn on for this device/)

  // Level change (including legacy `needs_owner` normalization) + device toggle + remove
  await ctrl.setLevel('agents')
  assert.equal(ctrl.st.level, 'agents')
  assert.equal(ctrl.summary(), '1 device · Up to my agents')
  await ctrl.setLevel('off')
  assert.equal(ctrl.st.level, 'off')
  assert.equal(ctrl.summary(), 'Off')
  await ctrl.setLevel('needs_owner')
  assert.equal(ctrl.st.level, 'agents')
  await ctrl.toggleDevice('dev-1111222233334444', false)
  assert.equal(ctrl.st.devices[0].enabled, false)
  await ctrl.removeDevice('dev-1111222233334444')
  assert.equal(ctrl.st.devices.length, 0)
  assert.equal(unsubscribed, true)

  // State 3: iOS not installed to Home Screen
  fakeWin.navigator.userAgent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 Version/18.4 Mobile/15E148 Safari/604.1'
  ctrl.detectEnvironment()
  assert.equal(ctrl.st.iosNeedsInstall, true)
  const t3 = renderText()
  assert.match(t3, /Add Loam to your Home Screen first/)
  assert.doesNotMatch(t3, /Turn on for this device/)
})

test('server.js relays notification settings, subscriptions, devices, presence, and never relays /notifications/send', async (t) => {
  const json = (res, body) => {
    res.writeHead(200, { 'content-type': 'application/json' })
    res.end(JSON.stringify(body))
  }
  const broker = await fakeBroker({
    'GET /v1/settings/notifications': (req, res) => json(res, { level: 'everything', vapid_public_key: 'testkey', devices: [] }),
    'PATCH /v1/settings/notifications': (req, res, url, raw) => json(res, { level: JSON.parse(raw).level, vapid_public_key: 'testkey', devices: [] }),
    'POST /v1/notifications/subscriptions': (req, res) => json(res, { ok: true, device: { id: 'dev-aabbccddeeff0011' }, level: 'everything', devices: [] }),
    'PATCH /v1/notifications/devices/dev-aabbccddeeff0011': (req, res) => json(res, { ok: true, device: { id: 'dev-aabbccddeeff0011', enabled: false }, level: 'everything', devices: [] }),
    'DELETE /v1/notifications/devices/dev-aabbccddeeff0011': (req, res) => json(res, { ok: true, id: 'dev-aabbccddeeff0011', level: 'everything', devices: [] }),
    'POST /v1/notifications/presence': (req, res) => json(res, { ok: true }),
  })
  const app = await appAgainst(broker)
  t.after(closing(app, broker))

  const r1 = await fetch(`${app.url}/api/settings/notifications`)
  assert.equal(r1.status, 200)
  assert.equal((await r1.json()).level, 'everything')

  const r2 = await fetch(`${app.url}/api/settings/notifications`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ level: 'agents' }),
  })
  assert.equal(r2.status, 200)
  assert.equal((await r2.json()).level, 'agents')

  const r3 = await fetch(`${app.url}/api/notifications/subscriptions`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ endpoint: 'https://fcm.googleapis.com/fcm/send/abc', keys: { p256dh: 'x', auth: 'y' } }),
  })
  assert.equal(r3.status, 200)

  const r4 = await fetch(`${app.url}/api/notifications/devices/dev-aabbccddeeff0011`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ enabled: false }),
  })
  assert.equal(r4.status, 200)

  const r5 = await fetch(`${app.url}/api/notifications/devices/dev-aabbccddeeff0011`, { method: 'DELETE' })
  assert.equal(r5.status, 200)

  const r6 = await fetch(`${app.url}/api/notifications/presence`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ endpoint_hash: '0123456789abcdef01234567', threads: ['t-1'] }),
  })
  assert.equal(r6.status, 200)

  // /notifications/send must NOT be reachable from browsers via /api.
  const r7 = await fetch(`${app.url}/api/notifications/send`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ by: 'ada', text: 'hi' }),
  })
  assert.equal(r7.status, 404)
})
