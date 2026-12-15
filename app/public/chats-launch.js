const snapshotKey = fixture => `loam.chats.titles.v1${fixture ? '.fixture' : ''}`

// Save the list that was read, without IDs, previews, messages or actions.
export function saveChatTitles(rows, fixture) {
  const titles = rows.filter(row => !row.archived).slice(0, 10)
    .map(row => [typeof row.title === 'string' ? row.title.slice(0, 160) : '', Boolean(row.pinned)])
  try { localStorage.setItem(snapshotKey(fixture), JSON.stringify(titles)) } catch { /* Storage is optional. */ }
}

export function forgetChatTitles() {
  try { localStorage.removeItem(snapshotKey(false)) } catch { /* Storage is optional. */ }
}

// Only called by the saved document, which contains the normal app's head
// resources in an inert template. Load those resources after the local paint.
function startSavedChats() {
  if (location.pathname !== '/') return location.replace('/?live-chats=1')
  const fixture = location.search === '?threads=fixture'
  const workspace = history.state?.workspace
  const show = !location.hash && (!workspace || workspace.tab === 'chats' && workspace.front === 'list')
  const view = document.getElementById('saved-chats')
  const root = document.getElementById('app')
  const status = view.querySelector('p')
  const link = view.querySelector('a')
  link.href = fixture ? '/?threads=fixture&live-chats=1' : '/?live-chats=1'
  link.hidden = !navigator.onLine
  let titles
  try { titles = JSON.parse(localStorage.getItem(snapshotKey(fixture))) } catch { /* Nothing to show yet. */ }
  if (show && Array.isArray(titles)) {
    for (const [label, pinned] of [['Pinned', true], ['Recent', false]]) {
      const rows = titles.slice(0, 10).filter(row => Array.isArray(row) && typeof row[0] === 'string' && row[1] === pinned)
      if (!rows.length) continue
      const heading = document.createElement('h2')
      heading.textContent = label
      const list = document.createElement('ul')
      for (const [title] of rows) {
        const row = document.createElement('li')
        row.textContent = title || 'New thread'
        list.append(row)
      }
      view.querySelector('section').append(heading, list)
    }
    status.textContent = navigator.onLine ? 'Last known on this device' : 'Offline · Last known on this device'
    root.inert = true
    window.addEventListener('storage', event => {
      if (event.newValue === null && (event.key === snapshotKey(fixture) || event.key === null)) {
        titles = null
        view.querySelectorAll('h2, ul').forEach(node => node.remove())
        status.textContent = 'No saved Chats'
      }
    })
  } else {
    view.remove()
  }

  const start = async () => {
    const template = document.getElementById('live-resources')
    if (!template) return
    link.hidden = false
    if (Array.isArray(titles)) status.textContent = 'Last known on this device'
    const resources = [...template.content.children]
    template.remove()
    try {
      await Promise.all(resources.map(source => {
        const node = document.createElement(source.localName)
        for (const attr of source.attributes) node.setAttribute(attr.name, attr.value)
        if (node.localName === 'script') node.async = false
        const ready = node.localName === 'script' || node.rel === 'stylesheet'
          ? new Promise(resolve => { node.onload = node.onerror = resolve }) : null
        document.head.append(node)
        return ready
      }))
      await import('/app.js')
    } catch {
      if (!view.isConnected) root.before(view)
      status.textContent = show && Array.isArray(titles) ? 'Could not connect · Last known on this device' : 'Could not open Chats'
    }
  }
  if (show && !navigator.onLine) {
    if (!view.isConnected) { status.textContent = 'Offline · No saved Chats'; root.before(view) }
    window.addEventListener('online', start, { once: true })
  } else if (view.isConnected) {
    requestAnimationFrame(() => requestAnimationFrame(start))
    setTimeout(start, 100) // Background tabs may never receive a frame.
  } else start()
}
