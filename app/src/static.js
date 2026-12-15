// Files out of one directory. No index of directories, no traversal out of it,
// no cache of its own beyond the browser's.

import { createHash } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { readFile, stat } from 'node:fs/promises'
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

export function createStatic(root) {
  const base = path.resolve(root)
  let launch

  return async function serve(req, res, pathname) {
    if (pathname === '/chats-launch.html') {
      const page = await (launch ??= launchDocument(base).catch(() => null))
      if (!page) return false
      const policy = res.getHeader('content-security-policy')
      res.writeHead(200, {
        'content-type': TYPES.get('.html'), 'cache-control': 'no-cache',
        'x-loam-chats-launch': '1',
        'content-security-policy': `${policy}; script-src-elem 'self' ${page.script}; style-src 'self' ${page.style}`,
      })
      res.end(req.method === 'HEAD' ? undefined : page.html)
      return true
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

async function launchDocument(base) {
  const [index, css, source] = await Promise.all(['index.html', 'chats-launch.css', 'chats-launch.js']
    .map(async file => (await readFile(path.join(base, file), 'utf8')).replace(/\r\n?/g, '\n')))
  const script = `${source}\nstartSavedChats()`
  const hash = text => `'sha256-${createHash('sha256').update(text).digest('base64')}'`
  const html = index.replace('<!-- app-resources -->', '<template id="live-resources">')
    .replace('<!-- /app-resources -->', '</template>')
    .replace('</head>', () => `<style>${css}</style></head>`)
    .replace('<script type="module" src="/app.js"></script>', () =>
      `<main id="saved-chats"><section><h1>Chats</h1><p>Last known on this device</p><a href="/?live-chats=1">Open live Chats</a></section></main>\n` +
      `<script type="module">${script}</script>`)
  return { html, script: hash(script), style: hash(css) }
}
