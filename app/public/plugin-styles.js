// Trusted plugin CSS is ordinary CSS. Its layer is a cascade ordering promise,
// not a selector allowlist. One ordered set of links follows Loam's sheets.
export function createPluginStyles(doc = globalThis.document, changed = () => {}) {
  const entries = new Set()
  let serial = 0, revision = 0, holds = 0
  const base = href => href.split('?')[0]
  function order() {
    const wanted = [...entries].sort((a, b) => (a.row.layer === 'yours') - (b.row.layer === 'yours') || a.serial - b.serial)
      .flatMap(entry => entry.pending ? [entry.link, entry.pending] : [entry.link])
    const managed = new Set(wanted)
    const placed = [...doc.head.children].filter(node => managed.has(node))
    for (const [index, node] of wanted.entries()) {
      // Reappending a loaded stylesheet detaches its CSS until a fresh fetch
      // finishes. Catalog refreshes follow sends and other ordinary writes;
      // leave correctly ordered sheets attached, including during hot reload.
      if (node === placed[index]) continue
      doc.head.insertBefore(node, placed[index] ?? null)
      const previous = placed.indexOf(node)
      if (previous >= 0) placed.splice(previous, 1)
      placed.splice(index, 0, node)
    }
  }
  // A plugin restarted or re-keyed by a catalog change removes its sheet and
  // adds the same one back. While a hold is open (the loader's apply), a
  // removed sheet stays attached and a matching add() adopts it, so there is
  // never a frame in which that plugin's CSS is missing. Whatever nobody
  // adopted is dropped when the last hold closes.
  function drop(entry) { entries.delete(entry); entry.link.remove(); entry.pending?.remove() }
  function sweep() { if (!holds) for (const entry of [...entries]) if (entry.released) drop(entry) }
  function hold() {
    holds++
    let open = true
    return () => { if (open) { open = false; holds--; sweep() } }
  }
  function handle(entry) {
    let live = true
    return { remove() {
      if (!live) return
      live = false
      if (!entries.has(entry)) return
      if (holds) entry.released = true; else drop(entry)
    } }
  }
  function add(row, file, local = false) {
    const link = doc.createElement('link')
    link.rel = 'stylesheet'
    link.href = local && row.local ? new URL('../' + file, new URL(row.local, globalThis.location?.href ?? 'http://localhost')).pathname : `/api/plugins/${encodeURIComponent(row.id)}/files/${file.split('/').map(encodeURIComponent).join('/')}`
    link.dataset.plugin = row.id
    const kept = [...entries].find(entry => entry.released && entry.row.id === row.id && base(entry.link.href) === base(link.href))
    if (kept) { kept.released = false; kept.row = row; order(); return handle(kept) }
    const entry = { row, link, fresh: true, loading: true, pending: null, serial: ++serial }
    link.onload = link.onerror = () => {
      if (entries.has(entry) && entry.loading) { entry.loading = false; changed() }
    }
    entries.add(entry); order()
    return handle(entry)
  }
  function refresh() {
    for (const entry of entries) {
      if (entry.fresh) { entry.fresh = false; continue }
      if (entry.row.layer !== 'yours' || entry.released) continue
      entry.pending?.remove()
      const next = doc.createElement('link')
      next.rel = 'stylesheet'; next.dataset.plugin = entry.row.id
      next.href = entry.link.href.split('?')[0] + `?load=${++revision}`
      entry.pending = next
      next.onload = () => {
        if (!entries.has(entry) || entry.pending !== next) return
        entry.link.remove(); entry.link = next; entry.pending = null; order()
        if (entry.loading) { entry.loading = false; changed() }
      }
      next.onerror = () => { if (entry.pending === next) entry.pending = null; next.remove() }
    }
    order()
  }
  const loading = id => [...entries].some(entry => entry.row.id === id && entry.loading)
  return { add, order, refresh, loading, hold }
}
