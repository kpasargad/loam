// Files out of one directory. The app document pins bundled styles and fonts
// to one content version; stable URLs and dynamic assets still revalidate.

import { createHash } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { readdir, readFile, stat } from 'node:fs/promises'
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

async function styleRelease(root) {
  const files = new Map()
  async function visit(dir = '') {
    for (const entry of await readdir(path.join(root, dir), { withFileTypes: true })) {
      const name = path.posix.join(dir, entry.name)
      if (entry.isDirectory()) await visit(name)
      else if (entry.isFile() && /\.(css|woff2)$/.test(name)) files.set(name, await readFile(path.join(root, name)))
    }
  }
  await visit()
  const hash = createHash('sha256').update('styles-v1\0')
  for (const name of [...files.keys()].sort()) {
    hash.update(name).update('\0').update(createHash('sha256').update(files.get(name)).digest())
  }
  const prefix = `/static/styles/${hash.digest('hex')}/`
  for (const [name, bytes] of files) {
    if (!name.endsWith('.css')) continue
    const css = bytes.toString('utf8').replace(/url\((['"]?)\/([^'"()]+)\1\)/g, (match, quote, file) =>
      files.has(file) ? `url(${quote}${prefix}${file}${quote})` : match)
    files.set(name, Buffer.from(css))
  }
  const index = await readFile(path.join(root, 'index.html'), 'utf8')
  const html = index.replace(/\bhref="\/([^"?#]+)"/g, (match, name) =>
    files.has(name) ? `href="${prefix}${name}"` : match)
  const worker = await readFile(path.join(root, 'sw.js'), 'utf8')
  return { files, prefix, html, worker: `const LOAM_STYLE_PREFIX = ${JSON.stringify(prefix)};\n${worker}` }
}

function sendBytes(req, res, body, type, cache) {
  res.writeHead(200, { 'content-type': type, 'content-length': Buffer.byteLength(body), 'cache-control': cache })
  res.end(req.method === 'HEAD' ? undefined : body)
  return true
}

export function createStatic(root) {
  const base = path.resolve(root)
  const release = styleRelease(base).catch(() => null)

  return async function serve(req, res, pathname) {
    if (pathname === '/' || pathname === '/index.html' || pathname === '/sw.js' || pathname.startsWith('/static/styles/')) {
      const current = await release
      if (current && pathname === '/sw.js') return sendBytes(req, res, current.worker, TYPES.get('.js'), 'no-cache')
      if (current && (pathname === '/' || pathname === '/index.html')) return sendBytes(req, res, current.html, TYPES.get('.html'), 'no-cache')
      if (pathname.startsWith('/static/styles/')) {
        const name = current && pathname.startsWith(current.prefix) && pathname.slice(current.prefix.length)
        const bytes = name && current.files.get(name)
        return bytes ? sendBytes(req, res, bytes, TYPES.get(path.extname(name)), 'private, max-age=31536000, immutable') : false
      }
    }
    const rel = pathname === '/' ? 'index.html' : decodeURIComponent(pathname).replace(/^\/+/, '')
    const file = path.resolve(base, rel)
    if (file !== base && !file.startsWith(base + path.sep)) return false

    let info
    try {
      info = await stat(file)
    } catch {
      return false
    }
    if (!info.isFile()) return false

    const type = TYPES.get(path.extname(file).toLowerCase()) ?? 'application/octet-stream'
    res.writeHead(200, {
      'content-type': type,
      'content-length': info.size,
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
