// Loam service worker — installability, Web Share Target relay, and Web Push.
//
// Only bundled, content-versioned styles and fonts are cached. Documents,
// thread data and plugin assets always follow the network. POST /_share still
// relays Android WebAPK payloads to the matching enabled plugins.

const SW_VERSION = 'loam-sw-4'
const stylePrefix = typeof LOAM_STYLE_PREFIX === 'undefined' ? null : LOAM_STYLE_PREFIX
const STYLE_CACHE = 'loam-styles:'
const SHARE_ACTION = '/_share'
const SHARE_DB_NAME = 'loam-share-v1'
const SHARE_DB_STORE = 'pending'
const SHARE_TTL_MS = 15 * 60 * 1000

self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', (event) => event.waitUntil((async () => {
  if (stylePrefix) {
    try {
      const old = (await caches.keys()).filter(name => name.startsWith(STYLE_CACHE) && name !== STYLE_CACHE + stylePrefix)
      await Promise.all(old.slice(0, -1).map(name => caches.delete(name)))
    } catch { /* Still claim clients for Share and Push without Cache Storage. */ }
  }
  await self.clients.claim()
})()))

async function versionedStyle(request, prefix) {
  let cache
  try {
    const name = STYLE_CACHE + prefix
    if (prefix === stylePrefix || (await caches.keys()).includes(name)) {
      cache = await caches.open(name)
      const saved = await cache.match(request)
      if (saved) return saved
    }
  } catch { /* Cache Storage may be unavailable. */ }
  const response = await fetch(request)
  const type = new URL(request.url).pathname.endsWith('.css') ? 'text/css' : 'font/woff2'
  if (prefix === stylePrefix && cache && response.status === 200 && !response.redirected &&
      response.headers.get('cache-control')?.includes('immutable') && response.headers.get('content-type')?.startsWith(type)) {
    try { await cache.put(request, response.clone()) } catch { /* Still return the network response. */ }
  }
  return response
}

function safeSameOriginPath(value) {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return false
  for (let i = 0; i < value.length; i++) {
    const c = value.charCodeAt(i)
    if (c <= 32 || value[i] === '\\') return false
  }
  const pathPart = value.split('#', 1)[0].split('?', 1)[0]
  return !pathPart.includes('//') && !pathPart.split('/').includes('..')
}

function redirect303(pathOrUrl) {
  const dest = safeSameOriginPath(pathOrUrl) ? pathOrUrl : '/'
  return Response.redirect(new URL(dest, self.location.origin).href, 303)
}

function lookupPath(obj, dotted) {
  let cur = obj
  for (const part of dotted.split('.')) {
    if (cur == null || typeof cur !== 'object') return undefined
    cur = cur[part]
  }
  return cur
}

function resolveTemplate(template, data) {
  if (typeof template !== 'string' || !template) return '/'
  const rendered = template.replace(/\{([A-Za-z0-9_.-]+)\}/g, (_, key) => {
    const val = lookupPath(data, key)
    if (val === undefined || val === null) return ''
    return encodeURIComponent(String(val))
  })
  return safeSameOriginPath(rendered) ? rendered : '/'
}

function pickRedirect(target, responseData) {
  if (responseData && typeof responseData.redirect === 'string' && safeSameOriginPath(responseData.redirect)) {
    return responseData.redirect
  }
  return resolveTemplate(target.redirect || `/x/${encodeURIComponent(target.pluginId)}/`, responseData || {})
}

function fileMatchesToken(file, rawToken) {
  const token = String(rawToken || '').trim().toLowerCase()
  if (!token) return false
  const name = String(file?.name || '').toLowerCase()
  const type = String(file?.type || '').split(';', 1)[0].trim().toLowerCase()
  if (token === '*/*') return true
  if (token.startsWith('.')) return name.endsWith(token)
  if (token.endsWith('/*')) return type.startsWith(token.slice(0, -1))
  return type === token
}

function matchShareTargets(targets, payload) {
  if (!Array.isArray(targets)) return []
  const files = payload.files || []
  if (files.length > 0) {
    return targets.filter((target) => {
      const accept = Array.isArray(target?.accept) ? target.accept : []
      if (accept.length === 0) return false
      return files.every((file) => accept.some((token) => fileMatchesToken(file, token)))
    })
  }
  if (payload.title || payload.text || payload.url) {
    return targets.filter((target) => target?.acceptsText === true)
  }
  return []
}

function appendTextFields(fd, payload) {
  if (payload.title) fd.append('title', payload.title)
  if (payload.text) fd.append('text', payload.text)
  if (payload.url) fd.append('url', payload.url)
}

async function relayToTarget(target, payload) {
  const field = target.field || 'file'
  const files = payload.files || []
  let lastData = {}

  const sendOnce = async (batch) => {
    const fd = new FormData()
    for (const file of batch) {
      fd.append(field, file, file.name || 'shared-file')
    }
    appendTextFields(fd, payload)
    const res = await fetch(target.endpoint, {
      method: 'POST',
      body: fd,
      credentials: 'same-origin',
    })
    const ctype = (res.headers.get('content-type') || '').toLowerCase()
    const data = ctype.includes('json') ? await res.json().catch(() => ({})) : {}
    if (!res.ok) {
      const errMsg = typeof data?.error === 'string' && data.error.trim()
        ? data.error.trim()
        : `Upload failed (${res.status})`
      return { ok: false, status: res.status, error: errMsg }
    }
    lastData = data && typeof data === 'object' ? data : {}
    return { ok: true, data: lastData }
  }

  if (files.length === 0) {
    const res = await sendOnce([])
    if (!res.ok) return res
  } else if (target.multiple) {
    const res = await sendOnce(files)
    if (!res.ok) return res
  } else {
    for (const file of files) {
      const res = await sendOnce([file])
      if (!res.ok) return res
    }
  }

  return { ok: true, redirect: pickRedirect(target, lastData), data: lastData }
}

function openShareDb() {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('IndexedDB unavailable'))
      return
    }
    const req = indexedDB.open(SHARE_DB_NAME, 1)
    req.onupgradeneeded = () => {
      const db = req.result
      if (!db.objectStoreNames.contains(SHARE_DB_STORE)) {
        db.createObjectStore(SHARE_DB_STORE, { keyPath: 'id' })
      }
    }
    req.onsuccess = () => resolve(req.result)
    req.onerror = () => reject(req.error || new Error('Could not open share store'))
  })
}

async function savePendingShare(record) {
  const db = await openShareDb()
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(SHARE_DB_STORE, 'readwrite')
      const store = tx.objectStore(SHARE_DB_STORE)
      const cutoff = Date.now() - SHARE_TTL_MS
      const cursorReq = store.openCursor()
      cursorReq.onsuccess = () => {
        const cursor = cursorReq.result
        if (cursor) {
          if (!cursor.value?.createdAt || cursor.value.createdAt < cutoff) {
            cursor.delete()
          }
          cursor.continue()
        }
      }
      store.put(record)
      tx.oncomplete = () => resolve()
      tx.onerror = () => reject(tx.error || new Error('Could not save pending share'))
    })
  } finally {
    db.close()
  }
}

function makeShareId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

async function handleShare(request) {
  try {
    const form = await request.formData()
    const files = []
    for (const [, value] of form.entries()) {
      if (value && typeof value !== 'string') {
        files.push(value)
      }
    }
    const readStr = (key) => {
      const v = form.get(key)
      return typeof v === 'string' ? v.trim() : ''
    }
    const payload = {
      files,
      title: readStr('title'),
      text: readStr('text'),
      url: readStr('url'),
    }

    if (payload.files.length === 0 && !payload.title && !payload.text && !payload.url) {
      return redirect303(`${SHARE_ACTION}?status=empty`)
    }

    const targetsRes = await fetch('/api/share-targets', {
      credentials: 'same-origin',
      cache: 'no-store',
    })
    const ctype = (targetsRes.headers.get('content-type') || '').toLowerCase()
    if (targetsRes.status === 401 || targetsRes.status === 403 || targetsRes.redirected || !ctype.includes('json')) {
      return redirect303(`${SHARE_ACTION}?status=signin`)
    }
    if (!targetsRes.ok) {
      return redirect303(`${SHARE_ACTION}?status=unavailable`)
    }
    const body = await targetsRes.json().catch(() => ({}))
    const targets = Array.isArray(body?.targets) ? body.targets : []
    const matches = matchShareTargets(targets, payload)

    if (matches.length === 0) {
      const names = payload.files.map((f) => f.name).filter(Boolean).slice(0, 3)
      const q = new URLSearchParams({ status: 'no-target' })
      if (names.length > 0) q.set('names', names.join(', '))
      return redirect303(`${SHARE_ACTION}?${q.toString()}`)
    }

    if (matches.length === 1) {
      const target = matches[0]
      const result = await relayToTarget(target, payload)
      if (result.ok) {
        return redirect303(result.redirect)
      }
      if (target.errorRedirect) {
        return redirect303(resolveTemplate(target.errorRedirect, { error: result.error }))
      }
      const q = new URLSearchParams({
        status: 'error',
        target: target.label || target.pluginId,
        error: result.error,
      })
      return redirect303(`${SHARE_ACTION}?${q.toString()}`)
    }

    // Multiple plugins match: hand the payload to the chooser page via IndexedDB.
    const id = makeShareId()
    try {
      await savePendingShare({
        id,
        createdAt: Date.now(),
        files: payload.files,
        title: payload.title,
        text: payload.text,
        url: payload.url,
        targets: matches,
      })
      return redirect303(`${SHARE_ACTION}?id=${encodeURIComponent(id)}`)
    } catch {
      // If IndexedDB is unavailable, fall back to the first matching plugin
      // rather than dropping the shared file.
      const fallback = await relayToTarget(matches[0], payload)
      if (fallback.ok) return redirect303(fallback.redirect)
      const q = new URLSearchParams({
        status: 'error',
        target: matches[0].label || matches[0].pluginId,
        error: fallback.error,
      })
      return redirect303(`${SHARE_ACTION}?${q.toString()}`)
    }
  } catch (err) {
    const q = new URLSearchParams({
      status: 'error',
      error: String(err?.message || 'Could not receive the shared item.'),
    })
    return redirect303(`${SHARE_ACTION}?${q.toString()}`)
  }
}

self.addEventListener('fetch', (event) => {
  const { request } = event
  let url
  try {
    url = new URL(request.url)
  } catch {
    return
  }
  if (url.origin !== self.location.origin) return
  if (request.method === 'POST' && url.pathname === SHARE_ACTION) {
    event.respondWith(handleShare(request))
  } else if (stylePrefix && request.method === 'GET' && request.mode !== 'navigate' && !url.search) {
    const match = /^(\/static\/styles\/[a-f0-9]{64}\/)\S+\.(?:css|woff2)$/.exec(url.pathname)
    if (match) event.respondWith(versionedStyle(request, match[1]))
  }
})

// ------------------------------------------------------------------ web push

function threadIdFromPath(pathname) {
  if (typeof pathname !== 'string') return null
  const match = /^\/threads\/([^/?#]+)\/?$/.exec(pathname)
  if (!match) return null
  try {
    return decodeURIComponent(match[1])
  } catch {
    return null
  }
}

function sameOriginPathFromUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return null
  if (safeSameOriginPath(rawUrl)) return rawUrl
  try {
    const parsed = new URL(rawUrl, self.location.origin)
    if (parsed.origin !== self.location.origin) return null
    const rel = `${parsed.pathname}${parsed.search}${parsed.hash}`
    return safeSameOriginPath(rel) ? rel : null
  } catch {
    return null
  }
}

function extractPushNotification(raw) {
  const obj = raw && typeof raw === 'object' ? raw : {}
  const inner = obj.notification && typeof obj.notification === 'object' ? obj.notification : obj
  const data = inner.data && typeof inner.data === 'object' ? { ...inner.data } : {}
  const targetPath = sameOriginPathFromUrl(data.url)
    || sameOriginPathFromUrl(inner.navigate)
    || sameOriginPathFromUrl(obj.url)
    || '/'
  const thread = (typeof data.thread === 'string' && data.thread)
    ? data.thread
    : threadIdFromPath(targetPath)
  const file = (typeof data.file === 'string' && data.file) ? data.file : null
  const title = typeof inner.title === 'string' && inner.title.trim() ? inner.title.trim() : 'Loam'
  const body = typeof inner.body === 'string' ? inner.body : ''
  const tag = typeof inner.tag === 'string' && inner.tag.trim() ? inner.tag.trim() : undefined
  const icon = sameOriginPathFromUrl(inner.icon) || '/icon-192.png'
  const badge = '/icon-192.png'
  return {
    title,
    body,
    icon,
    badge,
    tag,
    renotify: Boolean(tag),
    data: { ...data, url: targetPath, thread, file },
  }
}

function askClient(client, message, timeoutMs) {
  return new Promise((resolve) => {
    if (typeof MessageChannel === 'undefined' || typeof client?.postMessage !== 'function') {
      resolve(null)
      return
    }
    const channel = new MessageChannel()
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      try { channel.port1.close() } catch {}
      resolve(value)
    }
    const timer = setTimeout(() => finish(null), timeoutMs)
    channel.port1.onmessage = (ev) => finish(ev?.data ?? null)
    try {
      client.postMessage(message, [channel.port2])
    } catch {
      finish(null)
    }
  })
}

async function isThreadVisibleInAnyClient(threadId) {
  if (!threadId || !self.clients?.matchAll) return false
  const list = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
  for (const client of list) {
    if (client.visibilityState !== 'visible') continue
    const reply = await askClient(client, { type: 'loam:notification-check', thread: threadId }, 350)
    if (reply && typeof reply.visible === 'boolean') {
      if (reply.visible) return true
      continue
    }
    // Client did not answer in time: fall back to checking its URL.
    const path = sameOriginPathFromUrl(client.url)
    if (path && threadIdFromPath(path.split('?', 1)[0].split('#', 1)[0]) === threadId) {
      return true
    }
  }
  return false
}

async function handlePush(event) {
  let raw = {}
  if (event?.data) {
    try {
      raw = event.data.json()
    } catch {
      try {
        const text = event.data.text()
        raw = text ? { title: 'Loam', body: text } : {}
      } catch {
        raw = {}
      }
    }
  }
  const n = extractPushNotification(raw)
  if (n.data.thread && await isThreadVisibleInAnyClient(n.data.thread)) {
    return { suppressed: true, notification: n }
  }
  const opts = {
    body: n.body,
    icon: n.icon,
    badge: n.badge,
    data: n.data,
  }
  if (n.tag) {
    opts.tag = n.tag
    opts.renotify = n.renotify
  }
  await self.registration.showNotification(n.title, opts)
  return { suppressed: false, notification: n }
}

async function handleNotificationClick(event) {
  try {
    event?.notification?.close?.()
  } catch {}
  const data = event?.notification?.data && typeof event.notification.data === 'object'
    ? event.notification.data
    : {}
  const targetPath = safeSameOriginPath(data.url) ? data.url : '/'
  const targetAbs = new URL(targetPath, self.location.origin).href
  const list = self.clients?.matchAll
    ? await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
    : []
  const candidates = list.filter((c) => {
    try {
      const u = new URL(c.url)
      return u.origin === self.location.origin && u.pathname !== SHARE_ACTION
    } catch {
      return false
    }
  })
  candidates.sort((a, b) => Number(Boolean(b.focused)) - Number(Boolean(a.focused))
    || Number(b.visibilityState === 'visible') - Number(a.visibilityState === 'visible'))
  const existing = candidates[0] || null
  if (existing) {
    try {
      if (typeof existing.focus === 'function') await existing.focus()
    } catch {}
    const reply = await askClient(existing, {
      type: 'loam:notification-open',
      url: targetPath,
      thread: typeof data.thread === 'string' ? data.thread : null,
      file: typeof data.file === 'string' ? data.file : null,
    }, 500)
    if (reply && reply.handled === true) return { action: 'messaged', url: targetPath }
    if (typeof existing.navigate === 'function') {
      try {
        await existing.navigate(targetAbs)
        return { action: 'navigated', url: targetPath }
      } catch {}
    }
  }
  if (self.clients?.openWindow) {
    await self.clients.openWindow(targetAbs)
    return { action: 'opened', url: targetPath }
  }
  return { action: 'none', url: targetPath }
}

function b64uToUint8Array(value) {
  const padded = value + '='.repeat((4 - (value.length % 4)) % 4)
  const raw = atob(padded.replace(/-/g, '+').replace(/_/g, '/'))
  const out = new Uint8Array(raw.length)
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i)
  return out
}

async function handlePushSubscriptionChange(event) {
  try {
    let next = event?.newSubscription || null
    if (!next && self.registration?.pushManager?.subscribe) {
      let appKey = event?.oldSubscription?.options?.applicationServerKey || null
      if (!appKey) {
        const res = await fetch('/api/settings/notifications', { credentials: 'same-origin', cache: 'no-store' })
        if (res.ok) {
          const data = await res.json().catch(() => null)
          if (typeof data?.vapid_public_key === 'string' && data.vapid_public_key) {
            appKey = b64uToUint8Array(data.vapid_public_key)
          }
        }
      }
      if (appKey) {
        next = await self.registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: appKey,
        })
      }
    }
    if (!next) return
    const sub = typeof next.toJSON === 'function' ? next.toJSON() : next
    if (!sub?.endpoint || !sub?.keys?.p256dh || !sub?.keys?.auth) return
    await fetch('/api/notifications/subscriptions', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        endpoint: sub.endpoint,
        keys: { p256dh: sub.keys.p256dh, auth: sub.keys.auth },
        old_endpoint: event?.oldSubscription?.endpoint || undefined,
        origin: self.location.origin,
      }),
    })
  } catch {}
}

self.addEventListener('push', (event) => {
  event.waitUntil(handlePush(event))
})

self.addEventListener('notificationclick', (event) => {
  event.waitUntil(handleNotificationClick(event))
})

self.addEventListener('pushsubscriptionchange', (event) => {
  event.waitUntil(handlePushSubscriptionChange(event))
})

// Exposed only when evaluated in a test sandbox; inert in browser workers.
if (typeof globalThis !== 'undefined' && globalThis.__LOAM_SW_TEST__) {
  globalThis.__LOAM_SW_EXPORTS__ = {
    SW_VERSION,
    SHARE_ACTION,
    fileMatchesToken,
    matchShareTargets,
    resolveTemplate,
    pickRedirect,
    relayToTarget,
    handleShare,
    threadIdFromPath,
    extractPushNotification,
    isThreadVisibleInAnyClient,
    handlePush,
    handleNotificationClick,
    handlePushSubscriptionChange,
  }
}
