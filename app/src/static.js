// Files out of one directory. No index of directories, no traversal out of it,
// no cache of its own beyond the browser's. Content-hash ETags are memoized
// per file (invalidated on stat change) so repeat opens revalidate with 304
// instead of re-downloading every asset while keeping `no-cache` freshness.

import { createHash } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { stat } from 'node:fs/promises'
import path from 'node:path'

const TYPES = new Map(Object.entries({
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
  '.png': 'image/png',
  '.webp': 'image/webp',
  '.avif': 'image/avif',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.txt': 'text/plain; charset=utf-8',
  '.mp3': 'audio/mpeg',
  // The three typefaces the design names, served from here rather than from a
  // font vendor at run time. See tools/fetch-fonts.js.
  '.woff2': 'font/woff2',
}))

const ETAG_RE = /(?:W\/)?"(?:[^"\\]|\\.)*"/g

// RFC 9110 §13.1.2: If-None-Match uses weak comparison (ignoring any W/
// prefix, which compressing proxies like Caddy add to strong ETags on the wire).
export function matchesIfNoneMatch(header, etag) {
  if (!header || !etag) return false
  const raw = Array.isArray(header) ? header.join(',') : String(header)
  const trimmed = raw.trim()
  if (!trimmed) return false
  if (trimmed === '*') return true
  const target = etag.startsWith('W/') ? etag.slice(2) : etag
  const tokens = trimmed.match(ETAG_RE)
  if (!tokens) return false
  for (const token of tokens) {
    const candidate = token.startsWith('W/') ? token.slice(2) : token
    if (candidate === target) return true
  }
  return false
}

export function strongEtag(bytes) {
  return `"${createHash('sha256').update(bytes).digest('hex').slice(0, 32)}"`
}

function hashFile(file) {
  return new Promise((resolve, reject) => {
    const hash = createHash('sha256')
    const stream = createReadStream(file)
    stream.on('data', chunk => hash.update(chunk))
    stream.on('error', reject)
    stream.on('end', () => resolve(`"${hash.digest('hex').slice(0, 32)}"`))
  })
}

export function createStatic(root, { hash = hashFile } = {}) {
  const base = path.resolve(root)
  const etags = new Map()    // file -> { stamp, etag }
  const hashing = new Map()  // `${file}\0${stamp}` -> Promise<string>

  async function etagFor(file, info) {
    const stamp = `${info.ino}:${info.size}:${info.mtimeNs}`
    const cached = etags.get(file)
    if (cached && cached.stamp === stamp) return cached.etag
    const flightKey = `${file}\0${stamp}`
    let pending = hashing.get(flightKey)
    if (!pending) {
      pending = hash(file).then(
        etag => {
          etags.set(file, { stamp, etag })
          return etag
        },
      ).finally(() => {
        if (hashing.get(flightKey) === pending) hashing.delete(flightKey)
      })
      hashing.set(flightKey, pending)
    }
    return await pending
  }

  return async function serve(req, res, pathname) {
    let rel
    try {
      rel = pathname === '/' ? 'index.html' : decodeURIComponent(pathname).replace(/^\/+/, '')
    } catch {
      return false
    }
    const file = path.resolve(base, rel)
    if (file !== base && !file.startsWith(base + path.sep)) return false

    let info
    try {
      info = await stat(file, { bigint: true })
    } catch {
      return false
    }
    if (!info.isFile()) return false

    const etag = await etagFor(file, info)
    if ((req.method === 'GET' || req.method === 'HEAD') && matchesIfNoneMatch(req.headers['if-none-match'], etag)) {
      res.writeHead(304, {
        etag,
        'cache-control': 'no-cache',
      })
      res.end()
      return true
    }

    const type = TYPES.get(path.extname(file).toLowerCase()) ?? 'application/octet-stream'
    res.writeHead(200, {
      'content-type': type,
      'content-length': Number(info.size),
      etag,
      // Revalidate everything. There is no build step and no fingerprinted
      // filename here, and a service worker cached by the browser keeps
      // control of the page long after it was replaced.
      'cache-control': 'no-cache',
    })
    if (req.method === 'HEAD') {
      res.end()
      return true
    }
    createReadStream(file).pipe(res)
    return true
  }
}
