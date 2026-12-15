// Merge enabled plugins' `contributes["web.shortcut"]` entries into the
// `shortcuts` of Loam's PWA manifest: what a long-press on the installed app's
// icon offers (Android, and desktop Chrome's right-click on the app). Each one
// opens Loam at `/?shortcut=<plugin>.<id>` by default, or a page under the
// declaring plugin's own `/x/<id>/`. The broker validated each
// entry (lib/loam_contributions.py); this checks again, because the manifest is
// what the browser installs.

const PLUGIN_ID = /^[a-z][a-z0-9-]*$/
const SHORTCUT_ID = /^[a-z][a-z0-9-]{0,30}$/
// Android shows four; the rest would be dropped by the launcher anyway.
export const SHORTCUTS_MAX = 4

function line(value, most) {
  if (typeof value !== 'string') return null
  const said = value.trim()
  return said && said.length <= most && !/[\u0000-\u001f]/.test(said) ? said : null
}

export function shortcutUrl(pluginId, id) {
  return `/?shortcut=${encodeURIComponent(`${pluginId}.${id}`)}`
}

function pluginPage(pluginId, url) {
  if (typeof url !== 'string' || url.length > 200) return null
  const prefix = `/x/${pluginId}/`
  if (!url.startsWith(prefix)) return null
  if (url === prefix) return url
  const segments = url.slice(prefix.length).replace(/\/$/, '').split('/')
  return segments.every(part => part && !/[^A-Za-z0-9._~-]/.test(part)
    && part !== '.' && part !== '..') ? url : null
}

export function extractShortcuts(plugins) {
  if (!Array.isArray(plugins)) return []
  const out = []
  const rows = plugins
    .filter(row => row && typeof row === 'object' && typeof row.id === 'string' && PLUGIN_ID.test(row.id)
      && row.effective === true && row.on === true && !row.broken
      && Array.isArray(row.contributes?.['web.shortcut']))
    .sort((a, b) => a.id.localeCompare(b.id))
  for (const row of rows) {
    for (const entry of row.contributes['web.shortcut']) {
      if (out.length >= SHORTCUTS_MAX) return out
      if (!entry || typeof entry !== 'object' || typeof entry.id !== 'string' || !SHORTCUT_ID.test(entry.id)) continue
      const name = line(entry.name, 60)
      if (!name) continue
      const url = entry.url === undefined ? shortcutUrl(row.id, entry.id) : pluginPage(row.id, entry.url)
      if (!url) continue
      const shortcut = { name, url }
      const short = line(entry.short_name, 30)
      if (short) shortcut.short_name = short
      const description = line(entry.description, 160)
      if (description) shortcut.description = description
      out.push(shortcut)
    }
  }
  return out
}

// The shortcuts carry Loam's own icon: a launcher draws a shortcut without one
// as a blank, and a plugin's icon may be an SVG, which a launcher will not take.
export function mergeShortcuts(baseManifest, shortcuts) {
  const base = { ...baseManifest }
  if (!Array.isArray(shortcuts) || shortcuts.length === 0) return base
  const icons = (base.icons ?? []).filter(icon => icon?.purpose !== 'maskable' && icon?.sizes === '192x192').slice(0, 1)
  return { ...base, shortcuts: shortcuts.map(s => ({ ...s, ...(icons.length ? { icons } : {}) })) }
}
