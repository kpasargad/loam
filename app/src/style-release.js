// Give bundled styles, their imports and fonts one content-versioned URL
// prefix. The browser's HTTP cache handles reuse across page loads.
import { createHash } from 'node:crypto'
import { readFile, readdir } from 'node:fs/promises'
import path from 'node:path'

const STYLE_ROOT = '/static/styles/'
const IMMUTABLE = 'private, max-age=31536000, immutable'
const digest = bytes => createHash('sha256').update(bytes).digest('hex')

async function readStyles(root) {
  const files = new Map()
  async function visit(dir = '') {
    for (const entry of await readdir(path.join(root, dir), { withFileTypes: true })) {
      const name = path.posix.join(dir, entry.name)
      if (entry.isDirectory()) await visit(name)
      else if (entry.isFile() && /\.(css|woff2)$/.test(name)) files.set(name, await readFile(path.join(root, name)))
    }
  }
  await visit()
  if (!files.size) return null

  const hash = createHash('sha256').update('styles-v1\0')
  for (const name of [...files.keys()].sort()) {
    hash.update(name).update('\0').update(createHash('sha256').update(files.get(name)).digest())
  }
  const prefix = `${STYLE_ROOT}${hash.digest('hex')}/`
  for (const [name, bytes] of files) {
    if (!name.endsWith('.css')) continue
    const css = bytes.toString('utf8').replace(/url\((['"]?)\/([^'"()]+)\1\)/g, (match, quote, file) =>
      files.has(file) ? `url(${quote}${prefix}${file}${quote})` : match)
    files.set(name, Buffer.from(css))
  }

  const index = await readFile(path.join(root, 'index.html'), 'utf8')
  const html = Buffer.from(index.replace(/\bhref="\/([^"?#]+)"/g, (match, name) =>
    files.has(name) ? `href="${prefix}${name}"` : match))
  return { files, prefix, html, etag: `"${digest(html)}"` }
}

function sendBytes(req, res, bytes, headers) {
  res.writeHead(200, { ...headers, 'content-length': bytes.length })
  res.end(req.method === 'HEAD' ? undefined : bytes)
  return true
}

export function withFingerprintedStyles(root, serveStatic) {
  const release = readStyles(root).catch(() => null)
  return async function serveStyles(req, res, pathname) {
    const index = pathname === '/' || pathname === '/index.html'
    if (!index && !pathname.startsWith(STYLE_ROOT)) return serveStatic(req, res, pathname)
    const current = await release
    if (!current) return index && serveStatic(req, res, pathname)
    if (index) {
      const headers = { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-cache', etag: current.etag }
      const tags = req.headers['if-none-match']
      if (tags?.trim() === '*' || tags?.match(/"[^"\r\n]*"/g)?.includes(current.etag)) {
        res.writeHead(304, headers)
        res.end()
        return true
      }
      return sendBytes(req, res, current.html, headers)
    }
    if (!pathname.startsWith(current.prefix)) return false
    const name = pathname.slice(current.prefix.length)
    const bytes = current.files.get(name)
    if (!bytes) return false
    const type = name.endsWith('.css') ? 'text/css; charset=utf-8' : 'font/woff2'
    return sendBytes(req, res, bytes, { 'content-type': type, 'cache-control': IMMUTABLE })
  }
}
