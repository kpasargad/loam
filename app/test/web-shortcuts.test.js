// Plugin-contributed app shortcuts (`contributes["web.shortcut"]`, 2026-12-13):
// merged into /manifest.webmanifest's `shortcuts`, each opening Loam's page at
// /?shortcut=<plugin>.<id>.

import test from 'node:test'
import assert from 'node:assert/strict'

import { extractShortcuts, mergeShortcuts, SHORTCUTS_MAX } from '../src/web-shortcuts.js'
import { fakeBroker, appAgainst, closing } from './harness.js'

const INBOX = {
  id: 'quick-inbox', name: 'Quick inbox', effective: true, on: true, broken: null, switch: 'plugin',
  has: { server: true, page: true },
  contributes: { 'web.shortcut': [{ id: 'capture', name: 'فکر سریع', short_name: 'فکر', description: 'A thought, into the Inbox' }] },
}

test('an enabled plugin\'s shortcut opens Loam at /?shortcut=<plugin>.<id>', () => {
  assert.deepEqual(extractShortcuts([INBOX]), [
    { name: 'فکر سریع', short_name: 'فکر', description: 'A thought, into the Inbox', url: '/?shortcut=quick-inbox.capture' },
  ])
})

test('a plugin that is off, broken or not effective offers no shortcut; bad entries are dropped', () => {
  assert.deepEqual(extractShortcuts([{ ...INBOX, on: false }]), [])
  assert.deepEqual(extractShortcuts([{ ...INBOX, broken: 'x' }]), [])
  assert.deepEqual(extractShortcuts([{ ...INBOX, effective: false }]), [])
  const bad = { ...INBOX, contributes: { 'web.shortcut': [{ id: 'Bad', name: 'x' }, { id: 'ok', name: '' }, { id: 'two', name: 'a\nb' }, null] } }
  assert.deepEqual(extractShortcuts([bad]), [])
  assert.deepEqual(extractShortcuts(null), [])
})

test('a page shortcut stays under the declaring plugin’s mount', () => {
  const pluginWith = url => ({ ...INBOX, contributes: { 'web.shortcut': [{ id: 'capture', name: 'Quick capture', url }] } })
  const valid = '/x/quick-inbox/capture/'
  assert.equal(extractShortcuts([pluginWith(valid)])[0].url, valid)
  for (const url of ['/x/another/capture', '/x/quick-inbox/../another', '/x/quick-inbox/%2e%2e/another',
    '//example.invalid/x/quick-inbox/', '/x/quick-inbox/capture?step=1']) {
    assert.deepEqual(extractShortcuts([pluginWith(url)]), [])
  }
})

test('no more than the launcher shows', () => {
  const many = { ...INBOX, contributes: { 'web.shortcut': Array.from({ length: 6 }, (_, i) => ({ id: `s${i}`, name: `S${i}` })) } }
  assert.equal(extractShortcuts([many]).length, SHORTCUTS_MAX)
})

test('a shortcut carries Loam\'s own 192px icon, not a maskable one', () => {
  const merged = mergeShortcuts({ name: 'Loam', icons: [
    { src: '/icon-maskable-192.png', sizes: '192x192', purpose: 'maskable' },
    { src: '/icon-192.png', sizes: '192x192', purpose: 'any' },
  ] }, extractShortcuts([INBOX]))
  assert.deepEqual(merged.shortcuts[0].icons, [{ src: '/icon-192.png', sizes: '192x192', purpose: 'any' }])
  assert.equal(mergeShortcuts({ name: 'Loam' }, []).shortcuts, undefined)
})

test('GET /manifest.webmanifest carries the shortcut beside the static manifest', async (t) => {
  const broker = await fakeBroker({
    'GET /v1/plugins': (req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ plugins: [INBOX] }))
    },
  })
  const app = await appAgainst(broker)
  t.after(closing(broker, app))
  const res = await fetch(`${app.url}/manifest.webmanifest`)
  assert.equal(res.status, 200)
  const manifest = await res.json()
  assert.equal(manifest.name, 'Loam')
  assert.equal(manifest.share_target, undefined)
  assert.equal(manifest.shortcuts.length, 1)
  assert.equal(manifest.shortcuts[0].url, '/?shortcut=quick-inbox.capture')
  assert.equal(manifest.shortcuts[0].icons[0].src, '/icon-192.png')
})
