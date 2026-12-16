// Lightweight, once-per-launch browser timeline collector.
// Records navigation timing, resource/API timings (start, duration, size, cache
// status), and key UI milestones, then beacons one compact JSON record to the
// host when the list becomes tappable (or at 60 s / pagehide, whichever first).
// Never includes message content, query values, or credentials.

const MAX_BEACON_BYTES = 56 * 1024
const DEFAULT_TIMEOUT_MS = 60_000

function round1(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.round(value * 10) / 10
    : undefined
}

function nonNegInt(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.round(value)
    : 0
}

export function sanitizeUrlPath(raw, origin = '') {
  if (typeof raw !== 'string' || !raw) return '/'
  try {
    const u = new URL(raw, origin || 'http://loam.local')
    const pathname = u.pathname || '/'
    if (origin && u.origin && u.origin !== origin && !raw.startsWith('/')) {
      return `external:${u.host}${pathname}`.slice(0, 200)
    }
    return pathname.slice(0, 200)
  } catch {
    const clean = raw.split('?')[0].split('#')[0]
    return (clean.startsWith('/') ? clean : `/${clean}`).slice(0, 200)
  }
}

export function classifyResource(pathname, initiatorType = '') {
  if (pathname.startsWith('/api/plugins/') && pathname.includes('/files/')) return 'plugin'
  if (pathname.startsWith('/api/')) return 'api'
  if (/\.(?:woff2?|ttf|otf)(?:$|\?)/i.test(pathname) || initiatorType === 'font') return 'font'
  if (/\.css$/i.test(pathname) || initiatorType === 'css' || initiatorType === 'link') return 'css'
  if (/\.(?:m?js)$/i.test(pathname) || initiatorType === 'script') return 'script'
  if (/\.(?:png|jpe?g|webp|gif|svg|ico|avif)$/i.test(pathname) || initiatorType === 'img') return 'img'
  if (initiatorType === 'fetch' || initiatorType === 'xmlhttprequest') return 'api'
  return 'other'
}

export function cacheStatusOf(entry) {
  const delivery = entry?.deliveryType || ''
  const status = typeof entry?.responseStatus === 'number' ? entry.responseStatus : 0
  const transfer = typeof entry?.transferSize === 'number' ? entry.transferSize : 0
  const encoded = typeof entry?.encodedBodySize === 'number' ? entry.encodedBodySize : 0
  const decoded = typeof entry?.decodedBodySize === 'number' ? entry.decodedBodySize : 0

  if (status === 304) return { cached: false, cache: 'revalidated' }
  if (delivery === 'cache') {
    // Chromium reports 304 revalidations with deliveryType='cache', responseStatus=200,
    // and transferSize>0 (~300 B headers) rather than transferSize=0 (pure local hit).
    if (transfer > 0) return { cached: false, cache: 'revalidated' }
    return { cached: true, cache: 'hit' }
  }
  if (transfer === 0 && (decoded > 0 || encoded > 0)) return { cached: true, cache: 'hit' }
  if (transfer > 0) {
    if (encoded > 0 && transfer < encoded && transfer <= 512) {
      return { cached: false, cache: 'revalidated' }
    }
    return { cached: false, cache: 'miss' }
  }
  return { cached: false, cache: 'unknown' }
}

export function deviceClass(doc = globalThis.document, win = globalThis.window) {
  const kind = doc?.documentElement?.dataset?.deviceKind
  if (kind === 'phone') return 'phone'
  if (typeof win?.innerWidth === 'number' && win.innerWidth > 0 && win.innerWidth < 800) return 'phone'
  return 'desktop'
}

export function connectionInfo(nav = globalThis.navigator) {
  const conn = nav?.connection || nav?.mozConnection || nav?.webkitConnection
  if (!conn || typeof conn !== 'object') return null
  const out = {}
  if (typeof conn.effectiveType === 'string' && conn.effectiveType) out.effective_type = conn.effectiveType
  if (typeof conn.type === 'string' && conn.type && conn.type !== 'unknown') out.type = conn.type
  if (typeof conn.rtt === 'number' && Number.isFinite(conn.rtt) && conn.rtt >= 0) out.rtt_ms = Math.round(conn.rtt)
  if (typeof conn.downlink === 'number' && Number.isFinite(conn.downlink) && conn.downlink >= 0) {
    out.downlink_mbps = Math.round(conn.downlink * 100) / 100
  }
  if (typeof conn.saveData === 'boolean') out.save_data = conn.saveData
  return Object.keys(out).length ? out : null
}

function readNavigation(perf) {
  const navEntry = perf?.getEntriesByType?.('navigation')?.[0]
  const out = {}
  if (navEntry) {
    if (typeof navEntry.type === 'string') out.type = navEntry.type
    if (typeof navEntry.nextHopProtocol === 'string' && navEntry.nextHopProtocol) out.protocol = navEntry.nextHopProtocol
    const redirect = navEntry.redirectEnd - navEntry.redirectStart
    if (redirect > 0) out.redirect_ms = round1(redirect)
    const dns = navEntry.domainLookupEnd - navEntry.domainLookupStart
    if (dns >= 0) out.dns_ms = round1(dns)
    const conn = navEntry.connectEnd - navEntry.connectStart
    if (conn >= 0) out.connect_ms = round1(conn)
    if (navEntry.secureConnectionStart > 0 && navEntry.connectEnd >= navEntry.secureConnectionStart) {
      out.tls_ms = round1(navEntry.connectEnd - navEntry.secureConnectionStart)
    }
    const base = navEntry.startTime || 0
    if (navEntry.responseStart >= base) out.ttfb_ms = round1(navEntry.responseStart - base)
    if (navEntry.responseEnd >= base) out.response_ms = round1(navEntry.responseEnd - base)
    if (navEntry.domInteractive >= base) out.dom_interactive_ms = round1(navEntry.domInteractive - base)
    if (navEntry.domContentLoadedEventEnd >= base) out.dom_content_loaded_ms = round1(navEntry.domContentLoadedEventEnd - base)
    if (navEntry.loadEventEnd >= base && navEntry.loadEventEnd > 0) out.load_event_ms = round1(navEntry.loadEventEnd - base)
    out.transfer_size = nonNegInt(navEntry.transferSize)
    out.decoded_size = nonNegInt(navEntry.decodedBodySize)
    out.cached = cacheStatusOf(navEntry).cached
  }
  const paints = perf?.getEntriesByType?.('paint') || []
  for (const p of paints) {
    if (p.name === 'first-paint') out.first_paint_ms = round1(p.startTime)
    else if (p.name === 'first-contentful-paint') out.first_contentful_paint_ms = round1(p.startTime)
  }
  return out
}

function readResources(perf, origin) {
  const raw = perf?.getEntriesByType?.('resource') || []
  const out = []
  for (const entry of raw) {
    const name = sanitizeUrlPath(entry.name, origin)
    if (name === '/api/launches') continue
    const start = round1(entry.startTime)
    const duration = round1(entry.duration)
    if (start === undefined || duration === undefined) continue
    const { cached, cache } = cacheStatusOf(entry)
    const item = {
      name,
      kind: classifyResource(name, entry.initiatorType || ''),
      initiator: typeof entry.initiatorType === 'string' ? entry.initiatorType : undefined,
      start_ms: start,
      duration_ms: duration,
      transfer_size: nonNegInt(entry.transferSize),
      decoded_size: nonNegInt(entry.decodedBodySize),
      cached,
      cache,
    }
    if (typeof entry.responseStatus === 'number' && entry.responseStatus > 0) item.status = entry.responseStatus
    if (typeof entry.nextHopProtocol === 'string' && entry.nextHopProtocol) item.protocol = entry.nextHopProtocol
    out.push(item)
  }
  out.sort((a, b) => a.start_ms - b.start_ms)
  return out
}

function fitToBeaconBudget(payload, maxBytes = MAX_BEACON_BYTES) {
  let json = JSON.stringify(payload)
  if (json.length <= maxBytes || !payload.resources?.length) return json

  // Keep every API/dynamic/slow resource; trim fastest cached static files first.
  const keepPriority = (r) => {
    const isDynamic = r.kind === 'api' || r.name === '/themes.css' || r.name === '/appearance-state.js' || r.name === '/manifest.webmanifest'
    if (isDynamic) return 3
    if (!r.cached && r.duration_ms >= 50) return 2
    if (r.duration_ms >= 100) return 2
    return r.cached ? 0 : 1
  }
  const indexed = payload.resources.map((r, i) => ({ r, i, pri: keepPriority(r) }))
  indexed.sort((a, b) => (a.pri - b.pri) || (a.r.duration_ms - b.r.duration_ms))

  const dropped = new Set()
  const step = Math.max(10, Math.ceil(indexed.length / 8))
  let cursor = 0
  while (json.length > maxBytes && cursor < indexed.length) {
    for (let k = 0; k < step && cursor < indexed.length; k++, cursor++) {
      dropped.add(indexed[cursor].i)
    }
    const trimmed = payload.resources.filter((_, idx) => !dropped.has(idx))
    const next = { ...payload, resources: trimmed, resources_dropped: dropped.size }
    json = JSON.stringify(next)
  }
  return json
}

export function buildLaunchPayload({
  reason = 'tappable',
  marks = {},
  inFlight = [],
  meta = {},
  perf = globalThis.performance,
  win = globalThis.window,
  doc = globalThis.document,
  nav = globalThis.navigator,
} = {}) {
  const origin = win?.location?.origin || ''
  const now = round1(perf?.now?.())
  const cleanMarks = {}
  for (const [k, v] of Object.entries(marks)) {
    const r = round1(v)
    if (r !== undefined) cleanMarks[k] = r
  }
  if (now !== undefined && cleanMarks.sent_ms === undefined) cleanMarks.sent_ms = now

  const resources = readResources(perf, origin)
  const pending = inFlight
    .map((item) => {
      const start = round1(item.start_ms)
      if (start === undefined) return null
      const elapsed = now !== undefined && now >= start ? round1(now - start) : undefined
      return { name: sanitizeUrlPath(item.name, origin), start_ms: start, ...(elapsed !== undefined ? { elapsed_ms: elapsed } : {}) }
    })
    .filter(Boolean)

  const standalone = Boolean(
    win?.matchMedia?.('(display-mode: standalone)')?.matches || nav?.standalone === true
  )

  return {
    v: 1,
    reason,
    device: deviceClass(doc, win),
    viewport: typeof win?.innerWidth === 'number'
      ? { w: Math.round(win.innerWidth), h: Math.round(win.innerHeight || 0), dpr: Math.round((win.devicePixelRatio || 1) * 100) / 100 }
      : undefined,
    standalone,
    connection: connectionInfo(nav),
    path: sanitizeUrlPath(win?.location?.pathname || '/', origin),
    screen: meta.screen || 'unknown',
    app_version: meta.appVersion || undefined,
    navigation: readNavigation(perf),
    marks: cleanMarks,
    resources,
    resources_total: resources.length,
    resources_dropped: 0,
    in_flight: pending,
  }
}

export function createLaunchTrace({
  endpoint = '/api/launches',
  timeoutMs = DEFAULT_TIMEOUT_MS,
  enabled = true,
  perf = globalThis.performance,
  win = globalThis.window,
  doc = globalThis.document,
  nav = globalThis.navigator,
  sendBeacon = null,
  fetchFn = null,
  raf = null,
  setTimeoutFn = globalThis.setTimeout,
  clearTimeoutFn = globalThis.clearTimeout,
} = {}) {
  const marks = {}
  const activeApi = new Map()
  let nextApiId = 1
  let sent = false
  let tappableScheduled = false
  let fallbackTimer = null
  const meta = { screen: 'unknown', appVersion: null }

  if (typeof globalThis.__loamBootMs === 'number' && Number.isFinite(globalThis.__loamBootMs)) {
    marks.boot_script_ms = globalThis.__loamBootMs
  }

  function nowMs() {
    try {
      return perf?.now?.()
    } catch {
      return undefined
    }
  }

  function mark(name, atMs) {
    if (!enabled || sent || !name) return
    const key = name.endsWith('_ms') ? name : `${name}_ms`
    if (marks[key] !== undefined) return
    const val = atMs !== undefined ? atMs : nowMs()
    if (typeof val === 'number' && Number.isFinite(val) && val >= 0) marks[key] = val
  }

  function trackApiStart(path) {
    if (!enabled || sent) return () => {}
    const id = nextApiId++
    const start = nowMs()
    if (typeof start === 'number' && Number.isFinite(start)) {
      activeApi.set(id, { name: path, start_ms: start })
    }
    return () => { activeApi.delete(id) }
  }

  function setMeta(next = {}) {
    if (next.screen) meta.screen = next.screen
    if (next.appVersion) meta.appVersion = next.appVersion
  }

  function deliver(json) {
    const beacon = sendBeacon ?? (typeof nav?.sendBeacon === 'function' ? nav.sendBeacon.bind(nav) : null)
    if (beacon) {
      try {
        const blob = typeof Blob === 'function' ? new Blob([json], { type: 'application/json' }) : json
        if (beacon(endpoint, blob)) return true
      } catch { /* fall through to keepalive fetch */ }
    }
    const doFetch = fetchFn ?? (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null)
    if (doFetch) {
      try {
        Promise.resolve(doFetch(endpoint, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: json,
          keepalive: true,
        })).catch(() => {})
        return true
      } catch { /* best-effort telemetry */ }
    }
    return false
  }

  function onPageHide() {
    flush('pagehide')
  }

  function cleanup() {
    if (fallbackTimer != null) {
      clearTimeoutFn?.(fallbackTimer)
      fallbackTimer = null
    }
    win?.removeEventListener?.('pagehide', onPageHide)
  }

  function flush(reason = 'tappable') {
    if (!enabled || sent) return false
    sent = true
    cleanup()
    try {
      const payload = buildLaunchPayload({
        reason,
        marks,
        inFlight: [...activeApi.values()],
        meta,
        perf,
        win,
        doc,
        nav,
      })
      const json = fitToBeaconBudget(payload)
      return deliver(json)
    } catch {
      return false
    }
  }

  function scheduleTappable(nextMeta) {
    if (!enabled || sent || tappableScheduled) return
    tappableScheduled = true
    if (nextMeta) setMeta(nextMeta)
    const afterFrame = () => {
      setTimeoutFn?.(() => {
        mark('list_tappable')
        flush('tappable')
      }, 0)
    }
    const reqFrame = raf ?? (typeof win?.requestAnimationFrame === 'function' ? win.requestAnimationFrame.bind(win) : null)
    if (reqFrame) reqFrame(afterFrame)
    else afterFrame()
  }

  if (enabled) {
    if (typeof setTimeoutFn === 'function' && timeoutMs > 0) {
      fallbackTimer = setTimeoutFn(() => flush('timeout_60s'), timeoutMs)
      fallbackTimer?.unref?.()
    }
    win?.addEventListener?.('pagehide', onPageHide, { once: true })
  }

  return {
    mark,
    trackApiStart,
    setMeta,
    scheduleTappable,
    flush,
    get sent() { return sent },
    get marks() { return { ...marks } },
  }
}
