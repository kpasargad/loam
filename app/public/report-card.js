// Built-in ready card for sending a scrubbed report to Loam's makers
// (`loam-filing-a-bug-or-feature`, fenced as ```card report=<id> [topic=<topic>]).
// Single source of truth: fetches the frozen preview directly from the server's
// reports store so agent text cannot alter what goes out, renders on the exact
// same `.thread-card` surface and "Leaves Loam" chrome as inline cards, and
// opens real clickable GitHub links without iframe popup restrictions.
import { h, kept } from './ui.js'
import { markdown } from './markdown.js'
import {
  COLLAPSED_FILE_LIMIT,
  describeEmptyHunkNote,
  describeFileChange,
  describeFileHeaderMeta,
  parseUnifiedDiff,
  significantCommits,
  splitSignoffLine,
} from './report-diff.js'

const KIND_LABELS = {
  bug: 'Bug',
  feature: 'Feature',
  idea: 'Idea',
  pr: 'Pull request',
}

function signerName(report) {
  const name = String(report?.identity?.name || '').trim()
  if (name) return name
  const m = /^Signed-off-by:\s+(.+?)\s+<[^>]+>\s*$/i.exec(String(report?.signoff || '').trim())
  if (m) return m[1].trim()
  return report?.account ? `@${report.account}` : ''
}

function renderMarkdownNode(mdText, expanded) {
  const nodes = markdown(String(mdText ?? ''), { onLink: false })
  return h('div', {
    class: `report-card-body report-card-md${expanded ? ' is-expanded' : ''}`,
  }, ...nodes)
}

function safeGithubUrl(raw) {
  const s = String(raw ?? '').trim()
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/issues(?:\/\d+(?:#issuecomment-\d+)?|\/new\?[^\s]*)$/.test(s)) return s
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/\d+(?:#issuecomment-\d+)?$/.test(s)) return s
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/compare\/[^\s]+$/.test(s)) return s
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/fork$/.test(s)) return s
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/blob\/[A-Za-z0-9_./-]+\/CLA\.md$/.test(s) && !s.includes('..')) return s
  if (/^https:\/\/github\.com\/login\/device(?:\?[A-Za-z0-9_=&%-]*)?$/.test(s)) return s
  return ''
}

function formatRemoved(removed) {
  if (!removed || typeof removed !== 'object') {
    return 'Checked for personal details — nothing personal was found.'
  }
  const entries = Object.entries(removed)
    .filter(([, n]) => Number(n) > 0)
    .sort(([a], [b]) => a.localeCompare(b))
  if (!entries.length) {
    return 'Checked for personal details — nothing personal was found.'
  }
  return `Taken out: ${entries.map(([what, n]) => `${what} (${n})`).join('; ')}.`
}

function issueShortLabel(repo, number, url) {
  if (repo && number) return `${repo}#${number}`
  const m = /^https:\/\/github\.com\/([^/]+\/[^/]+)\/(?:issues|pull)\/(\d+)$/.exec(String(url ?? ''))
  if (m) return `${m[1]}#${m[2]}`
  return String(url ?? '').replace(/^https:\/\//, '') || 'View on GitHub'
}

function renderSignoffNode(signoffLine) {
  const { prefix, local, domainParts } = splitSignoffLine(signoffLine)
  if (!local) return h('span', { class: 'report-card-signoff-text', text: prefix })
  const addrChildren = [local, h('wbr')]
  domainParts.forEach((part, idx) => {
    if (idx > 0) addrChildren.push(h('wbr'))
    addrChildren.push(part)
  })
  return h('span', { class: 'report-card-signoff-text' },
    prefix,
    h('span', { class: 'report-card-signoff-addr' }, ...addrChildren))
}

function renderChangesSummary(parsedFiles, fallbackFiles = []) {
  const rows = parsedFiles.length
    ? parsedFiles.map((file) => ({ name: file.path || 'File', stat: describeFileChange(file) }))
    : fallbackFiles.map((name) => ({ name: String(name), stat: '' }))
  const shown = rows.slice(0, COLLAPSED_FILE_LIMIT)
  const hiddenCount = rows.length - shown.length
  const children = shown.map((row) => h('div', { class: 'report-card-file-row' },
    h('span', { class: 'report-card-file-name', text: row.name }),
    row.stat ? h('span', { class: 'report-card-file-sep', 'aria-hidden': 'true', text: ' · ' }) : null,
    row.stat ? h('span', { class: 'report-card-file-stat', text: row.stat }) : null))
  if (hiddenCount > 0) {
    children.push(h('div', {
      class: 'report-card-files-more',
      text: `and ${hiddenCount} more ${hiddenCount === 1 ? 'file' : 'files'}`,
    }))
  }
  return h('div', { class: 'report-card-changes-summary' }, ...children)
}

function renderReadableDiff(parsedFiles, rawDiffText = '') {
  if (!parsedFiles.length) {
    return h('div', { class: 'report-card-body report-card-diff is-expanded' },
      h('div', { class: 'report-card-diff-note', text: String(rawDiffText ?? '').trim() || 'No changes.' }))
  }
  const sections = parsedFiles.map((file) => {
    const meta = describeFileHeaderMeta(file)
    const bodyNodes = []
    if (file.hunks.length) {
      file.hunks.forEach((hunk, hunkIdx) => {
        if (hunkIdx > 0) {
          bodyNodes.push(h('div', { class: 'report-card-diff-gap', 'aria-hidden': 'true' }))
        }
        const hunkLines = hunk.lines.map((line) => {
          if (line.kind === 'note') {
            return h('div', { class: 'report-card-diff-note', text: line.text })
          }
          const mark = line.kind === 'add' ? '+' : (line.kind === 'del' ? '−' : ' ')
          return h('div', { class: `report-card-diff-line is-${line.kind}` },
            h('span', { class: 'report-card-diff-mark', 'aria-hidden': 'true', text: mark }),
            h('span', { class: 'report-card-diff-code', text: line.text === '' ? '\u00A0' : line.text }))
        })
        bodyNodes.push(h('div', { class: 'report-card-diff-hunk' }, ...hunkLines))
      })
    } else {
      const note = describeEmptyHunkNote(file)
      if (note) bodyNodes.push(h('div', { class: 'report-card-diff-note', text: note }))
    }
    return h('div', { class: 'report-card-diff-file' },
      h('div', { class: 'report-card-diff-filehead' },
        h('span', { class: 'report-card-diff-filename', text: file.path || 'File' }),
        meta ? h('span', { class: 'report-card-diff-filemeta', text: meta }) : null),
      ...bodyNodes)
  })
  return h('div', { class: 'report-card-diff is-expanded' }, ...sections)
}

function arrowSvg() {
  const doc = globalThis.document
  if (!doc?.createElementNS) return h('span', { 'aria-hidden': 'true', text: '↗' })
  const ns = 'http://www.w3.org/2000/svg'
  const svg = doc.createElementNS(ns, 'svg')
  svg.setAttribute('viewBox', '0 0 12 12')
  svg.setAttribute('width', '12')
  svg.setAttribute('height', '12')
  svg.setAttribute('fill', 'none')
  svg.setAttribute('stroke', 'currentColor')
  svg.setAttribute('stroke-width', '1.4')
  svg.setAttribute('stroke-linecap', 'round')
  svg.setAttribute('stroke-linejoin', 'round')
  svg.setAttribute('aria-hidden', 'true')
  const path = doc.createElementNS(ns, 'path')
  path.setAttribute('d', 'M5 2H2v8h8V7M7 2h3v3M10 2 5.5 6.5')
  svg.appendChild(path)
  return svg
}

function checkSvg() {
  const doc = globalThis.document
  if (!doc?.createElementNS) return h('span', { 'aria-hidden': 'true', text: '✓' })
  const ns = 'http://www.w3.org/2000/svg'
  const svg = doc.createElementNS(ns, 'svg')
  svg.setAttribute('viewBox', '0 0 14 14')
  svg.setAttribute('width', '12')
  svg.setAttribute('height', '12')
  svg.setAttribute('fill', 'none')
  svg.setAttribute('stroke', 'currentColor')
  svg.setAttribute('stroke-width', '2')
  svg.setAttribute('stroke-linecap', 'round')
  svg.setAttribute('stroke-linejoin', 'round')
  svg.setAttribute('aria-hidden', 'true')
  const path = doc.createElementNS(ns, 'path')
  path.setAttribute('d', 'M2.75 7.3 5.6 10.15 11.25 4.2')
  svg.appendChild(path)
  return svg
}

function keySvg() {
  const doc = globalThis.document
  if (!doc?.createElementNS) return h('span', { 'aria-hidden': 'true', text: '⚷' })
  const ns = 'http://www.w3.org/2000/svg'
  const svg = doc.createElementNS(ns, 'svg')
  svg.setAttribute('viewBox', '0 0 14 14')
  svg.setAttribute('width', '12')
  svg.setAttribute('height', '12')
  svg.setAttribute('fill', 'none')
  svg.setAttribute('stroke', 'currentColor')
  svg.setAttribute('stroke-width', '1.5')
  svg.setAttribute('stroke-linecap', 'round')
  svg.setAttribute('stroke-linejoin', 'round')
  svg.setAttribute('aria-hidden', 'true')
  const circle = doc.createElementNS(ns, 'circle')
  circle.setAttribute('cx', '4.6')
  circle.setAttribute('cy', '7')
  circle.setAttribute('r', '2.6')
  const path = doc.createElementNS(ns, 'path')
  path.setAttribute('d', 'M7.2 7H12.5M10.4 7v2M12.2 7v1.5')
  svg.appendChild(circle)
  svg.appendChild(path)
  return svg
}

let popSerial = 0

export function createReportCardWidget({
  key,
  cardId,
  reportId,
  topic = '',
  title = '',
  basePath = null,
  api = null,
  state = null,
  canClose = true,
  contextMeta = null,
  onStateChange = null,
  onOpenThread = null,
  onOpenGithub = null,
}) {
  const root = h('div', {
    class: 'thread-card-wrap report-card-wrap',
    key,
    'data-card-id': cardId,
    'data-report-id': reportId,
  })
  const popId = `loam-rc-pop-${++popSerial}`
  const detailsId = `loam-rc-det-${popSerial}`
  const agreementId = `loam-rc-agr-${popSerial}`
  const rec = {
    api,
    basePath,
    state: state ? { ...state } : { status: 'open' },
    canClose,
    contextMeta,
    onStateChange,
    onOpenThread,
    onOpenGithub,
    data: null,
    loading: false,
    loaded: false,
    loadError: '',
    busy: '',
    autoDiscovering: false,
    grantPolling: false,
    grantTimer: null,
    grantFlowId: '',
    grantStatus: '',
    grantMessage: '',
    grantReason: '',
    grantPurpose: '',
    error: '',
    discoverNote: '',
    forkUrl: '',
    fallbackGithub: false,
    errorCode: '',
    popOpen: false,
    agreementOpen: false,
    detailsOpen: false,
    expanded: false,
    diffExpanded: false,
    sentExpanded: false,
    copiedKey: '',
    copyTimer: null,
    overflows: false,
    enteredOpen: false,
    awaitingReturn: false,
    returnWatchOn: false,
    lastAutoCheckAt: 0,
    retryTimer: null,
    didLoadAutoCheck: false,
    destroyed: false,
    fetchSerial: 0,
  }

  function effectiveOutcome() {
    const cs = rec.state || {}
    if (rec.data?.state === 'sent') return 'sent'
    if (cs.status === 'answered' && cs.kind === 'report_sent') return 'sent'
    if (rec.data?.state === 'pushed') return 'pushed'
    if (rec.data?.state === 'declined') return 'declined'
    if (cs.status === 'answered' && cs.kind === 'report_declined') return 'declined'
    if (cs.status === 'closed') return 'closed'
    if (rec.data?.state === 'missing') return 'missing'
    if (rec.data?.state === 'open') return 'open'
    if (rec.loadError) return 'load-error'
    return 'loading'
  }

  function activeDeviceGrant() {
    const dg = rec.data?.device_grant
    if (!dg || typeof dg !== 'object') return null
    const fid = String(dg.flow_id || '').trim()
    const ucode = String(dg.user_code || '').trim()
    const vuri = safeGithubUrl(dg.verification_uri || '')
    if (!fid || !ucode || !vuri) return null
    return { ...dg, flow_id: fid, user_code: ucode, verification_uri: vuri }
  }

  function stopGrantPoll() {
    clearTimeout(rec.grantTimer)
    rec.grantTimer = null
    rec.grantFlowId = ''
  }

  function pollDelayMs(seconds, fallback = 5) {
    const n = Number(seconds)
    const sec = Number.isFinite(n) && n > 0 ? n : fallback
    return Math.max(250, Math.min(Math.round(sec * 1000), 120000))
  }

  function scheduleGrantPoll(delayMs = null, { force = false } = {}) {
    if (rec.destroyed || !rec.api || !rec.basePath) return
    const flow = activeDeviceGrant()
    const mode = effectiveOutcome()
    const want = Boolean(flow) && (mode === 'pushed' || (mode === 'sent' && (flow.purpose === 'reply')))
    if (!want) {
      stopGrantPoll()
      return
    }
    if (rec.grantPolling) return
    if (rec.grantTimer && rec.grantFlowId === flow.flow_id && !force) return
    clearTimeout(rec.grantTimer)
    rec.grantFlowId = flow.flow_id
    const ms = delayMs !== null ? delayMs : pollDelayMs(flow.interval, 5)
    rec.grantTimer = setTimeout(() => {
      rec.grantTimer = null
      if (!rec.destroyed) doGrantPoll()
    }, ms)
  }

  function onReturnFromTab() {
    if (rec.destroyed) return
    if (globalThis.document?.visibilityState === 'hidden') return
    const flow = activeDeviceGrant()
    const mode = effectiveOutcome()
    if (flow && (mode === 'pushed' || (mode === 'sent' && flow.purpose === 'reply'))) {
      if (!rec.grantPolling) {
        clearTimeout(rec.grantTimer)
        rec.grantTimer = null
        doGrantPoll()
      }
      return
    }
    if (mode !== 'pushed') return
    const now = Date.now()
    const minGap = rec.awaitingReturn ? 1000 : 4000
    if (now - rec.lastAutoCheckAt < minGap) return
    doDiscover({ auto: true })
  }

  function syncReturnWatch(shouldWatch) {
    const want = Boolean(shouldWatch) && !rec.destroyed
    if (want === rec.returnWatchOn) return
    rec.returnWatchOn = want
    const doc = globalThis.document
    const win = globalThis.window
    if (want) {
      doc?.addEventListener?.('visibilitychange', onReturnFromTab)
      win?.addEventListener?.('focus', onReturnFromTab)
      win?.addEventListener?.('pageshow', onReturnFromTab)
    } else {
      doc?.removeEventListener?.('visibilitychange', onReturnFromTab)
      win?.removeEventListener?.('focus', onReturnFromTab)
      win?.removeEventListener?.('pageshow', onReturnFromTab)
      clearTimeout(rec.retryTimer)
      rec.retryTimer = null
    }
  }

  async function loadDraft({ force = false } = {}) {
    if (rec.destroyed || !rec.api || !rec.basePath) return
    if (rec.loading && !force) return
    if (rec.loaded && !force) return
    const seq = ++rec.fetchSerial
    rec.loading = true
    rec.loadError = ''
    render()
    try {
      const res = await rec.api('GET', `${rec.basePath}/report`)
      if (rec.destroyed || seq !== rec.fetchSerial) return
      rec.data = res || null
      if (res?.card_state && typeof res.card_state === 'object' && Object.keys(res.card_state).length) {
        rec.state = { ...rec.state, ...res.card_state }
      }
      rec.loaded = true
      rec.loading = false
      if (activeDeviceGrant()) {
        rec.grantStatus = 'pending'
        rec.grantReason = res?.grant_reason || res?.device_grant?.reason || rec.grantReason || 'missing'
        rec.grantPurpose = res?.device_grant?.purpose || (effectiveOutcome() === 'sent' ? 'reply' : 'pr')
      }
      render()
      if (activeDeviceGrant()) {
        scheduleGrantPoll()
      } else if (effectiveOutcome() === 'pushed' && !rec.didLoadAutoCheck) {
        rec.didLoadAutoCheck = true
        doDiscover({ auto: true })
      }
    } catch (err) {
      if (rec.destroyed || seq !== rec.fetchSerial) return
      rec.loading = false
      rec.loaded = true
      rec.loadError = err?.message || 'Could not load this report draft.'
      render()
    }
  }

  async function doClose() {
    if (rec.busy) return
    stopGrantPoll()
    rec.popOpen = false
    const prev = rec.state
    rec.state = { ...prev, status: 'closed' }
    render()
    if (rec.api && rec.basePath) {
      try {
        const res = await rec.api('POST', `${rec.basePath}/close`, {})
        if (res?.state) rec.state = res.state
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
      } catch {
        rec.state = prev
        render()
      }
    }
  }

  async function doReopen() {
    if (rec.busy) return
    const prev = rec.state
    rec.state = { ...prev, status: 'open' }
    render()
    if (rec.api && rec.basePath) {
      try {
        const res = await rec.api('POST', `${rec.basePath}/reopen`, {})
        if (res?.state) rec.state = res.state
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
        if (!rec.data) loadDraft({ force: true })
      } catch {
        rec.state = prev
        render()
      }
    }
  }

  async function doSend() {
    if (rec.busy || !rec.api || !rec.basePath) return
    rec.busy = 'send'
    rec.error = ''
    rec.discoverNote = ''
    rec.forkUrl = ''
    rec.errorCode = ''
    rec.popOpen = false
    render()
    try {
      const res = await rec.api('POST', `${rec.basePath}/report`, { action: 'send' })
      if (rec.destroyed) return
      rec.busy = ''
      rec.fallbackGithub = false
      rec.data = { ...(rec.data || {}), ...res }
      if (res?.state === 'pushed') {
        if (res?.card_state && typeof res.card_state === 'object') {
          rec.state = { ...rec.state, ...res.card_state }
        }
        if (activeDeviceGrant()) {
          rec.grantStatus = 'pending'
          rec.grantMessage = ''
          rec.grantReason = res?.grant_reason || res?.device_grant?.reason || 'missing'
          rec.grantPurpose = 'pr'
        } else {
          stopGrantPoll()
          rec.grantStatus = res?.grant_note ? 'fallback' : ''
          rec.grantMessage = res?.grant_note || ''
        }
        render()
        if (activeDeviceGrant()) scheduleGrantPoll(null, { force: true })
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
        return
      }
      if (activeDeviceGrant() && res?.updated) {
        rec.grantStatus = 'pending'
        rec.grantMessage = ''
        rec.grantReason = res?.grant_reason || res?.device_grant?.reason || 'missing'
        rec.grantPurpose = 'reply'
      } else {
        stopGrantPoll()
        rec.grantStatus = ''
        rec.grantMessage = ''
        rec.grantReason = ''
        rec.grantPurpose = ''
      }
      rec.state = res?.card_state || {
        status: 'answered',
        kind: 'report_sent',
        issue_url: res?.pr_url || res?.issue_url,
        issue_number: res?.pr_number || res?.issue_number,
        pr_url: res?.pr_url || null,
        pr_number: res?.pr_number || null,
        updated: Boolean(res?.updated),
        ...(res?.reply_result ? { reply: res.reply_result } : {}),
        repo: res?.repo,
        report_title: res?.report_title || rec.data?.report?.title || '',
        report_kind: res?.report_kind || rec.data?.report?.kind || '',
      }
      render()
      if (activeDeviceGrant() && res?.updated) scheduleGrantPoll(null, { force: true })
      rec.onStateChange?.({ cardId, state: rec.state, response: res })
    } catch (err) {
      if (rec.destroyed) return
      rec.busy = ''
      const body = err?.body && typeof err.body === 'object' ? err.body : null
      rec.errorCode = String(body?.code || '')
      rec.forkUrl = safeGithubUrl(body?.fork_url || '')
      rec.fallbackGithub = body?.fallback_github !== false && rec.errorCode !== 'privacy'
      rec.error = body?.error || err?.message || 'Could not reach the destination right now. Your draft is saved — try again.'
      render()
    }
  }

  async function doGrantStart({ purpose = 'pr', forceNew = false, reason = 'missing' } = {}) {
    if (rec.destroyed || rec.busy || !rec.api || !rec.basePath) return
    stopGrantPoll()
    rec.busy = 'grant_start'
    rec.error = ''
    rec.discoverNote = ''
    rec.grantMessage = ''
    render()
    try {
      const res = await rec.api('POST', `${rec.basePath}/report`, {
        action: 'grant_start',
        purpose,
        force_new: Boolean(forceNew),
        reason,
      })
      if (rec.destroyed) return
      rec.busy = ''
      rec.data = { ...(rec.data || {}), ...res }
      if (res?.state === 'sent' && purpose === 'pr') {
        rec.grantStatus = ''
        rec.grantMessage = ''
        rec.grantReason = ''
        rec.grantPurpose = ''
        rec.state = res?.card_state || {
          status: 'answered',
          kind: 'report_sent',
          issue_url: res?.pr_url || res?.issue_url,
          issue_number: res?.pr_number || res?.issue_number,
          pr_url: res?.pr_url || null,
          pr_number: res?.pr_number || null,
          repo: res?.repo,
          report_title: res?.report_title || rec.data?.report?.title || '',
          report_kind: 'pr',
        }
        render()
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
        return
      }
      if (activeDeviceGrant()) {
        rec.grantStatus = 'pending'
        rec.grantReason = res?.grant_reason || res?.device_grant?.reason || reason || 'missing'
        rec.grantPurpose = purpose
        render()
        scheduleGrantPoll(null, { force: true })
        return
      }
      rec.grantStatus = res?.grant_note ? 'fallback' : ''
      rec.grantMessage = res?.grant_note || ''
      render()
    } catch (err) {
      if (rec.destroyed) return
      rec.busy = ''
      const body = err?.body && typeof err.body === 'object' ? err.body : null
      rec.error = body?.error || err?.message || 'Could not start GitHub permission right now. You can still finish on GitHub below.'
      render()
    }
  }

  async function doGrantPoll() {
    if (rec.destroyed || rec.grantPolling || !rec.api || !rec.basePath) return
    const flow = activeDeviceGrant()
    if (!flow) {
      stopGrantPoll()
      return
    }
    const mode = effectiveOutcome()
    const isReply = flow.purpose === 'reply' || (mode === 'sent' && Boolean(rec.data?.updated || rec.state?.updated))
    if (mode !== 'pushed' && !(mode === 'sent' && isReply)) {
      stopGrantPoll()
      return
    }
    rec.grantPolling = true
    try {
      const res = await rec.api('POST', `${rec.basePath}/report`, {
        action: 'grant_poll',
        flow_id: flow.flow_id,
      })
      if (rec.destroyed) return
      rec.grantPolling = false
      const gstat = String(res?.grant_status || '')
      if (gstat === 'authorized' && res?.state === 'sent') {
        stopGrantPoll()
        rec.error = ''
        rec.discoverNote = ''
        rec.grantStatus = ''
        rec.grantMessage = ''
        rec.grantReason = ''
        rec.grantPurpose = ''
        rec.data = { ...(rec.data || {}), ...res, device_grant: null, grant_required: false }
        rec.state = res?.card_state || {
          status: 'answered',
          kind: 'report_sent',
          issue_url: res?.pr_url || res?.issue_url || rec.state?.issue_url,
          issue_number: res?.pr_number || res?.issue_number || rec.state?.issue_number,
          pr_url: res?.pr_url || rec.state?.pr_url || null,
          pr_number: res?.pr_number || rec.state?.pr_number || null,
          updated: Boolean(res?.updated || rec.state?.updated),
          ...(res?.reply_result ? { reply: res.reply_result } : {}),
          repo: res?.repo || rec.state?.repo,
          report_title: res?.report_title || rec.data?.report?.title || rec.state?.report_title || '',
          report_kind: 'pr',
        }
        render()
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
        return
      }
      if (gstat === 'pending') {
        const nextFlow = res?.device_grant || flow
        rec.data = { ...(rec.data || {}), device_grant: nextFlow, grant_required: true }
        rec.grantStatus = 'pending'
        if (rec.grantMessage && rec.grantStatus === 'pending') {
          rec.grantMessage = ''
          render()
        }
        const waitSec = res?.wait_seconds || res?.interval || nextFlow?.interval || flow.interval || 5
        scheduleGrantPoll(pollDelayMs(waitSec, 5), { force: true })
        return
      }
      if (gstat === 'expired' || gstat === 'denied' || gstat === 'wrong_account' || gstat === 'missing') {
        stopGrantPoll()
        rec.data = { ...(rec.data || {}), ...res, device_grant: null, grant_required: false }
        rec.grantStatus = gstat
        rec.grantPurpose = isReply ? 'reply' : 'pr'
        rec.grantMessage = res?.message || (
          gstat === 'expired'
            ? 'That one-time code expired. Get a new code, or finish on GitHub instead.'
            : (gstat === 'denied'
                ? 'Permission was cancelled on GitHub. Your change is still saved.'
                : 'That code is no longer active. Get a new code, or finish on GitHub instead.')
        )
        render()
        return
      }
      if (gstat === 'fallback') {
        stopGrantPoll()
        rec.data = { ...(rec.data || {}), ...res, device_grant: null, grant_required: false }
        rec.grantStatus = 'fallback'
        rec.grantPurpose = ''
        rec.grantMessage = res?.grant_note || res?.message || ''
        render()
        return
      }
      // Transient or unexpected error: stop on terminal codes, else retry cleanly.
      const ecode = String(res?.error_code || '')
      if (ecode === 'incorrect_device_code' || ecode === 'incorrect_client_credentials' || ecode === 'unsupported_grant_type' || ecode === 'invalid_actor') {
        stopGrantPoll()
        rec.data = { ...(rec.data || {}), device_grant: null, grant_required: false }
        rec.grantStatus = 'error'
        rec.grantPurpose = isReply ? 'reply' : 'pr'
        rec.grantMessage = res?.message || 'Could not complete GitHub permission. Get a new code or finish on GitHub.'
        render()
        return
      }
      rec.grantMessage = res?.message || 'Waiting to reach GitHub again…'
      render()
      scheduleGrantPoll(Math.max(pollDelayMs(flow.interval, 5), 5000), { force: true })
    } catch {
      if (rec.destroyed) return
      rec.grantPolling = false
      // Keep the flow active across transient blips / brief offline windows.
      if (activeDeviceGrant()) {
        scheduleGrantPoll(Math.max(pollDelayMs(flow.interval, 5), 5000), { force: true })
      }
    }
  }

  async function doGrantCancel() {
    if (rec.destroyed || rec.busy || !rec.api || !rec.basePath) return
    const flow = activeDeviceGrant()
    stopGrantPoll()
    rec.busy = 'grant_cancel'
    rec.error = ''
    render()
    try {
      await rec.api('POST', `${rec.basePath}/report`, {
        action: 'grant_cancel',
        ...(flow?.flow_id ? { flow_id: flow.flow_id } : {}),
      })
    } catch {
      // Fall back to local dismissal even if the cancel POST failed; the code expires on its own.
    }
    if (rec.destroyed) return
    rec.busy = ''
    if (rec.data) {
      rec.data = { ...rec.data, device_grant: null, grant_required: false, grant_reason: null }
    }
    rec.grantStatus = ''
    rec.grantMessage = ''
    rec.grantReason = ''
    rec.grantPurpose = ''
    render()
  }

  async function doDiscover({ auto = false } = {}) {
    if (rec.destroyed || rec.busy || rec.autoDiscovering || !rec.api || !rec.basePath) return
    if (effectiveOutcome() !== 'pushed') return
    const wasAwaiting = rec.awaitingReturn
    if (auto) {
      rec.autoDiscovering = true
      rec.lastAutoCheckAt = Date.now()
    } else {
      rec.busy = 'discover'
      rec.error = ''
      rec.discoverNote = ''
      render()
    }
    try {
      const res = await rec.api('POST', `${rec.basePath}/report`, { action: 'discover' })
      if (rec.destroyed) return
      if (auto) rec.autoDiscovering = false
      else rec.busy = ''
      rec.data = { ...(rec.data || {}), ...res }
      if (res?.found && res?.state === 'sent') {
        rec.awaitingReturn = false
        rec.discoverNote = ''
        rec.error = ''
        clearTimeout(rec.retryTimer)
        rec.retryTimer = null
        rec.state = res?.card_state || {
          status: 'answered',
          kind: 'report_sent',
          issue_url: res?.pr_url || res?.issue_url,
          issue_number: res?.pr_number || res?.issue_number,
          pr_url: res?.pr_url || null,
          pr_number: res?.pr_number || null,
          repo: res?.repo,
          report_title: res?.report_title || rec.data?.report?.title || '',
          report_kind: 'pr',
        }
        render()
        rec.onStateChange?.({ cardId, state: rec.state, response: res })
        return
      }
      if (auto) {
        if (wasAwaiting) {
          rec.awaitingReturn = false
          clearTimeout(rec.retryTimer)
          rec.retryTimer = setTimeout(() => {
            rec.retryTimer = null
            if (!rec.destroyed && effectiveOutcome() === 'pushed' && globalThis.document?.visibilityState !== 'hidden') {
              doDiscover({ auto: true })
            }
          }, 3000)
        }
      } else {
        rec.discoverNote = 'Not on GitHub yet — press the button on the GitHub page, then come back here.'
        render()
      }
    } catch (err) {
      if (rec.destroyed) return
      if (auto) {
        rec.autoDiscovering = false
      } else {
        rec.busy = ''
        const body = err?.body && typeof err.body === 'object' ? err.body : null
        rec.error = body?.error || err?.message || 'Could not check GitHub right now. Try again.'
        render()
      }
    }
  }

  async function doDecline() {
    if (rec.busy || !rec.api || !rec.basePath) return
    rec.busy = 'decline'
    rec.error = ''
    rec.errorCode = ''
    rec.popOpen = false
    render()
    try {
      const res = await rec.api('POST', `${rec.basePath}/report`, { action: 'decline' })
      if (rec.destroyed) return
      rec.busy = ''
      rec.data = { ...(rec.data || {}), ...res }
      rec.state = res?.card_state || {
        status: 'answered',
        kind: 'report_declined',
        topic: res?.topic || topic,
        report_title: res?.report_title || rec.data?.report?.title || '',
        report_kind: res?.report_kind || rec.data?.report?.kind || '',
      }
      render()
      rec.onStateChange?.({ cardId, state: rec.state, response: res })
    } catch (err) {
      if (rec.destroyed) return
      rec.busy = ''
      const body = err?.body && typeof err.body === 'object' ? err.body : null
      rec.error = body?.error || err?.message || 'Could not save your choice right now. Try again.'
      render()
    }
  }

  async function copyText(text, keyName = 'body') {
    if (!text) return
    try {
      await globalThis.navigator?.clipboard?.writeText(text)
      rec.copiedKey = keyName
      render()
      clearTimeout(rec.copyTimer)
      rec.copyTimer = setTimeout(() => {
        rec.copiedKey = ''
        if (!rec.destroyed) render()
      }, 2200)
    } catch {
      rec.error = 'Could not copy automatically — select the text above and copy it.'
      render()
    }
  }

  function measureOverflow(preEl, wrapEl, flagKey = 'overflows', expandedKey = 'expanded') {
    if (!preEl || rec[expandedKey]) return
    const check = () => {
      if (rec.destroyed || !preEl.isConnected || rec[expandedKey]) return
      const over = preEl.scrollHeight > preEl.clientHeight + 4
      if (over !== rec[flagKey]) {
        rec[flagKey] = over
        wrapEl?.classList?.toggle?.('has-overflow', over)
        const btn = wrapEl?.querySelector?.('.report-card-expand')
        if (btn) btn.hidden = !over
      }
    }
    if (typeof globalThis.requestAnimationFrame === 'function') globalThis.requestAnimationFrame(check)
    else check()
  }

  function buildContextNode() {
    if (!rec.contextMeta) return null
    return h('div', { class: 'thread-card-context' },
      h('span', { class: 'thread-card-context-label', text: rec.contextMeta.label }),
      rec.contextMeta.threadId && rec.onOpenThread
        ? h('button', {
            class: 'thread-card-context-link quietlink',
            type: 'button',
            text: 'Open thread',
            onclick: (e) => { e.stopPropagation(); rec.onOpenThread(rec.contextMeta.threadId) },
          })
        : null)
  }

  function buildAgreementPanel({
    version = '1.0',
    date = '',
    url = '',
    text = '',
  }) {
    const safeUrl = safeGithubUrl(url)
    const metaLabel = [
      'Contributor agreement',
      version ? `v${version}` : '',
      date,
    ].filter(Boolean).join(' · ')
    const raw = String(text || '').trim()
    const bodyNodes = raw
      ? markdown(raw, { onLink: false, soft: true })
      : [h('p', {
          text: 'You keep ownership of your work. It ships in Loam under AGPL-3.0-only, and you also give Loam’s owner the right to license it under other terms in the future without asking you again. Every version already published under the AGPL stays available under the AGPL.',
        })]
    return h('div', {
      class: 'report-card-agreement',
      id: agreementId,
      role: 'region',
      'aria-label': 'Contributor agreement',
    },
      h('div', { class: 'report-card-agreement-bar' },
        h('span', { class: 'report-card-agreement-meta', text: metaLabel }),
        safeUrl
          ? h('a', {
              class: 'report-card-agreement-link',
              href: safeUrl,
              target: '_blank',
              rel: 'noopener noreferrer',
            }, h('span', { text: 'GitHub' }), arrowSvg())
          : null),
      h('div', { class: 'report-card-agreement-body' }, ...bodyNodes))
  }

  function buildPrDetailsNode({
    repoName,
    baseBranch = 'main',
    baseLabel = '',
    updatesPr = null,
    issueNum = null,
    forkRepo = '',
    headBranch = '',
    signoffLine = '',
    signoffNote = '',
    agreementLine = '',
    agreementVersion = '',
    agreementUrl = '',
    agreementNote = '',
    standalone = false,
  }) {
    const destText = issueNum
      ? `${repoName}#${issueNum}${baseBranch ? ` · ${baseBranch}` : ''}`
      : (updatesPr
          ? `${repoName}#${updatesPr} · ${baseBranch}`
          : [repoName, baseBranch, baseLabel ? `from ${baseLabel}` : ''].filter(Boolean).join(' · '))
    const copyTextVal = [forkRepo, headBranch].filter(Boolean).join(' · ')
    const safeAgrUrl = safeGithubUrl(agreementUrl)
    const hasCla = Boolean(agreementLine || agreementVersion)
    const rows = [
      h('div', { class: 'report-card-dl-row' },
        h('dt', { text: 'Repository' }),
        h('dd', { text: destText })),
    ]
    if (copyTextVal) {
      rows.push(
        h('div', { class: 'report-card-dl-row' },
          h('dt', { text: 'Your copy' }),
          h('dd', { text: copyTextVal })),
      )
    }
    if (signoffLine) {
      rows.push(
        h('div', { class: 'report-card-dl-row' },
          h('dt', { text: 'Sign-off line' }),
          h('dd', { class: 'report-card-dl-mono' },
            renderSignoffNode(signoffLine),
            h('button', {
              class: 'report-card-copy',
              type: 'button',
              text: rec.copiedKey === 'signoff' ? 'Copied' : 'Copy',
              onclick: (e) => { e.stopPropagation(); copyText(signoffLine, 'signoff') },
            }))),
      )
    }
    if (agreementLine) {
      rows.push(
        h('div', { class: 'report-card-dl-row' },
          h('dt', { text: 'Agreement line' }),
          h('dd', { class: 'report-card-dl-mono' },
            renderSignoffNode(agreementLine),
            h('button', {
              class: 'report-card-copy',
              type: 'button',
              text: rec.copiedKey === 'agreement' ? 'Copied' : 'Copy',
              onclick: (e) => { e.stopPropagation(); copyText(agreementLine, 'agreement') },
            }))),
      )
    }
    const defaultTermsNote = hasCla
      ? 'Certifies under DCO 1.1 that this change is yours to submit and agrees to Loam’s Individual Contributor License Agreement (CLA 1.0): you keep ownership of your work, it ships under AGPL-3.0-only, and you grant Loam’s owner the right to license it under other terms later.'
      : 'Signing off certifies under DCO 1.1 that you have the right to submit this change under Loam’s licence (AGPL-3.0-only).'
    rows.push(
      h('div', { class: 'report-card-dl-row' },
        h('dt', { text: hasCla ? 'Terms & licence' : 'Certificate & licence' }),
        h('dd', {},
          h('span', {
            text: hasCla
              ? `CLA ${agreementVersion || '1.0'} · DCO 1.1 · AGPL-3.0-only`
              : 'DCO 1.1 · AGPL-3.0-only',
          }),
          h('p', {
            class: 'report-card-dl-note',
            text: (hasCla ? (agreementNote || signoffNote) : signoffNote) || defaultTermsNote,
          }),
          safeAgrUrl
            ? h('a', {
                class: 'report-card-dl-link',
                href: safeAgrUrl,
                target: '_blank',
                rel: 'noopener noreferrer',
              }, h('span', { text: 'Read CLA.md on GitHub' }), arrowSvg())
            : null)),
    )
    return h('div', {
      class: `report-card-details${standalone ? ' is-standalone' : ''}`,
      id: standalone ? undefined : detailsId,
    }, h('dl', { class: 'report-card-dl' }, ...rows))
  }

  function buildChangesBox({
    diffText = '',
    files = [],
    commits = [],
    githubCommits = null,
    githubFiles = null,
    reportTitle = '',
    expanded = false,
    collapsible = false,
    isSent = false,
  }) {
    const parsedFiles = parseUnifiedDiff(diffText)
    const fileCount = Number.isInteger(githubFiles) ? githubFiles : (files.length || parsedFiles.length)
    const commitCount = Number.isInteger(githubCommits) ? githubCommits : commits.length
    const countParts = []
    if (commitCount > 0) countParts.push(`${commitCount} ${commitCount === 1 ? 'commit' : 'commits'}`)
    if (fileCount > 0) countParts.push(`${fileCount} ${fileCount === 1 ? 'file' : 'files'}`)
    const label = countParts.length
      ? `What changes · ${countParts.join(' · ')}`
      : 'What changes'
    const shownCommits = significantCommits(commits, reportTitle)
    const commitSummary = shownCommits.length
      ? h('div', { class: 'report-card-commits' },
          ...shownCommits.map((c) => h('div', { class: 'report-card-commit-row' },
            h('span', { class: 'report-card-commit-dot', 'aria-hidden': 'true', text: '•' }),
            h('span', { class: 'report-card-commit-subj', text: c.subject || c.sha || '' }))))
      : null
    const showExpanded = !collapsible || expanded
    const hasDiffContent = Boolean(String(diffText || '').trim())
    const bodyEl = showExpanded
      ? renderReadableDiff(parsedFiles, diffText)
      : renderChangesSummary(parsedFiles, files)
    const toggleBtn = collapsible && hasDiffContent
      ? h('button', {
          class: 'report-card-expand',
          type: 'button',
          'aria-expanded': String(expanded),
          text: expanded ? 'Show less' : 'Show all',
          onclick: (e) => {
            e.stopPropagation()
            rec.diffExpanded = !rec.diffExpanded
            render()
          },
        })
      : null
    return h('div', {
      class: `report-card-preview${isSent ? ' is-sent-preview' : ''} is-diff${showExpanded ? ' is-expanded' : ''}`,
    },
      h('div', { class: 'report-card-preview-bar' },
        h('span', { class: 'report-card-preview-label', text: label }),
        h('button', {
          class: 'report-card-copy',
          type: 'button',
          text: rec.copiedKey === 'diff' ? 'Copied' : 'Copy',
          onclick: (e) => { e.stopPropagation(); copyText(diffText || '', 'diff') },
        })),
      commitSummary,
      bodyEl,
      toggleBtn)
  }

  function buildCodeBoxNode(flow) {
    return h('div', { class: 'report-card-codebox', role: 'group', 'aria-label': 'One-time GitHub code' },
      h('span', { class: 'report-card-codebox-label', text: 'Enter this code on GitHub' }),
      h('div', { class: 'report-card-codebox-row' },
        h('code', { class: 'report-card-code', 'data-user-code': flow.user_code, text: flow.user_code }),
        h('button', {
          class: 'report-card-code-copy',
          type: 'button',
          text: rec.copiedKey === 'code' ? 'Copied' : 'Copy code',
          onclick: (e) => { e.stopPropagation(); copyText(flow.user_code, 'code') },
        })))
  }

  function render() {
    const mode = effectiveOutcome()
    const liveGrant = activeDeviceGrant()
    syncReturnWatch(mode === 'pushed' || (mode === 'sent' && Boolean(liveGrant && liveGrant.purpose === 'reply')))
    if (!liveGrant) stopGrantPoll()
    root.dataset.cardState = mode
    root.className = 'thread-card-wrap report-card-wrap'

    if (!rec.api || !rec.basePath) {
      root.replaceChildren(
        h('div', { class: 'thread-card-aside stale' }, title || 'Report to Loam’s makers'),
      )
      return
    }

    if (mode === 'closed') {
      root.replaceChildren(
        h('div', { class: 'thread-card-aside' },
          'You closed this · ',
          h('button', {
            class: 'thread-card-reopen',
            type: 'button',
            text: 'open again',
            onclick: (e) => { e.stopPropagation(); doReopen() },
          })),
      )
      return
    }

    if (mode === 'pushed') {
      const report = rec.data?.report || null
      const repoName = rec.data?.repo || report?.repo || 'loamhq/loam'
      const baseBranch = report?.base_branch || 'main'
      const baseLabel = report?.base_label || ''
      const forkRepo = rec.data?.fork_repo || report?.fork_repo || ''
      const headBranch = rec.data?.head_branch || report?.head_branch || ''
      const accountLogin = liveGrant?.account || report?.account || rec.data?.github_now_login || ''
      const compareUrl = safeGithubUrl(rec.data?.compare_url || '')
      const compareFits = rec.data?.compare_fits !== false
      const rTitle = report?.title || rec.data?.report_title || title || 'Offer to Loam’s makers'
      const bodyText = typeof report?.body === 'string' ? report.body : ''
      const diffText = typeof report?.diff === 'string' ? report.diff : ''
      const files = Array.isArray(report?.files) ? report.files : []
      const signoffLine = report?.signoff || ''
      const metaNode = buildContextNode()
      const closeBtn = rec.canClose
        ? h('button', {
            class: 'thread-card-close',
            type: 'button',
            disabled: Boolean(rec.busy),
            'aria-label': 'Close for now',
            title: 'Close for now',
            onclick: (e) => { e.stopPropagation(); doClose() },
          }, h('span', { 'aria-hidden': 'true', text: '×' }))
        : null
      const outTag = h('span', { class: 'thread-card-out is-static' }, arrowSvg(), h('span', { text: 'Leaves Loam' }))
      const terminalGrant = !liveGrant
        && rec.grantPurpose !== 'reply'
        && (rec.grantStatus === 'expired' || rec.grantStatus === 'denied' || rec.grantStatus === 'wrong_account' || rec.grantStatus === 'missing' || rec.grantStatus === 'error')
      const showGrant = Boolean(liveGrant && liveGrant.purpose !== 'reply') || terminalGrant

      const sharedDetailsNodes = [
        rec.sentExpanded && bodyText
          ? h('div', { class: 'report-card-preview is-sent-preview' },
              h('div', { class: 'report-card-preview-bar' },
                h('span', { class: 'report-card-preview-label', text: 'What it says' }),
                h('button', {
                  class: 'report-card-copy',
                  type: 'button',
                  text: rec.copiedKey === 'body' ? 'Copied' : 'Copy',
                  onclick: (e) => { e.stopPropagation(); copyText(bodyText, 'body') },
                })),
              renderMarkdownNode(bodyText, true))
          : null,
        rec.sentExpanded && diffText
          ? buildChangesBox({
              diffText,
              files,
              commits: Array.isArray(report?.commits) ? report.commits : [],
              githubCommits: report?.github_commits,
              githubFiles: report?.github_files,
              reportTitle: rTitle,
              expanded: true,
              collapsible: false,
              isSent: true,
            })
          : null,
        rec.sentExpanded
          ? buildPrDetailsNode({
              repoName,
              baseBranch,
              baseLabel,
              forkRepo,
              headBranch,
              signoffLine,
              signoffNote: report?.signoff_note,
              agreementLine: report?.agreement || '',
              agreementVersion: report?.agreement_version || (report?.agreement ? (rec.data?.agreement_version || '1.0') : ''),
              agreementUrl: report?.agreement_url || rec.data?.agreement_url || '',
              agreementNote: report?.agreement_note || '',
              standalone: true,
            })
          : null,
      ]
      const detailsBtn = (bodyText || diffText || signoffLine)
        ? h('button', {
            class: 'report-card-toggle',
            type: 'button',
            'aria-expanded': String(rec.sentExpanded),
            text: rec.sentExpanded ? 'Hide details' : 'Details',
            onclick: (e) => {
              e.stopPropagation()
              rec.sentExpanded = !rec.sentExpanded
              render()
            },
          })
        : null

      if (showGrant) {
        const gReason = rec.grantReason || liveGrant?.reason || rec.data?.grant_reason || 'missing'
        const isRenewal = gReason === 'expired' || gReason === 'revoked'
        const statusLabel = isRenewal ? 'Allow again on GitHub' : 'Allow once on GitHub'
        const acctParts = accountLogin
          ? [' in your name (', h('strong', { text: `@${accountLogin}` }), ')']
          : [' in your name']
        const scopeCopy = isRenewal
          ? h('p', { class: 'report-card-hint is-pushed-hint' },
              'Your earlier GitHub permission expired or was removed — your change is already saved. Allow Loam to open pull requests to Loam',
              ...acctParts,
              '; nothing else.')
          : h('p', { class: 'report-card-hint is-pushed-hint' },
              'Your change is ready. Allow Loam once to open pull requests to Loam',
              ...acctParts,
              '; nothing else. After this, Send opens them directly.')
        const isAlertMsg = rec.grantStatus === 'wrong_account' || rec.grantStatus === 'error'
        const grantActions = []
        if (liveGrant) {
          grantActions.push(
            h('a', {
              class: 'report-card-btn primary',
              href: liveGrant.verification_uri,
              target: '_blank',
              rel: 'noopener noreferrer',
              onclick: () => { rec.awaitingReturn = true },
            }, h('span', { text: 'Open GitHub to allow' }), arrowSvg()),
          )
          grantActions.push(
            h('button', {
              class: 'report-card-btn',
              type: 'button',
              disabled: Boolean(rec.busy),
              text: rec.busy === 'grant_cancel' ? 'Cancelling…' : 'Cancel',
              onclick: (e) => { e.stopPropagation(); doGrantCancel() },
            }),
          )
        } else {
          grantActions.push(
            h('button', {
              class: 'report-card-btn primary',
              type: 'button',
              disabled: Boolean(rec.busy),
              text: rec.busy === 'grant_start' ? 'Getting code…' : 'Get a new code',
              onclick: (e) => { e.stopPropagation(); doGrantStart({ purpose: 'pr', forceNew: true, reason: gReason }) },
            }),
          )
          if (compareUrl) {
            grantActions.push(
              h('a', {
                class: 'report-card-btn',
                href: compareUrl,
                target: '_blank',
                rel: 'noopener noreferrer',
                onclick: () => {
                  rec.awaitingReturn = true
                  rec.lastAutoCheckAt = 0
                },
              }, h('span', { text: 'Finish on GitHub' }), arrowSvg()),
            )
          }
        }
        const footerItems = []
        if (liveGrant && compareUrl) {
          footerItems.push(
            h('a', {
              class: 'report-card-toggle report-card-fallback-link',
              href: compareUrl,
              target: '_blank',
              rel: 'noopener noreferrer',
              onclick: () => {
                rec.awaitingReturn = true
                rec.lastAutoCheckAt = 0
              },
            }, h('span', { text: 'Open on GitHub instead' }), arrowSvg()),
          )
        }
        if (!compareFits && bodyText) {
          footerItems.push(
            h('button', {
              class: 'report-card-toggle',
              type: 'button',
              text: rec.copiedKey === 'body' ? 'Copied' : 'Copy what it says',
              onclick: (e) => { e.stopPropagation(); copyText(bodyText, 'body') },
            }),
          )
        }
        if (detailsBtn) footerItems.push(detailsBtn)

        root.dataset.grantState = liveGrant ? 'pending' : (rec.grantStatus || 'ended')
        const card = h('section', {
          class: 'thread-card report-card is-pushed is-grant',
          role: 'status',
          'aria-label': `${statusLabel}: ${rTitle}`,
        },
          h('div', { class: 'thread-card-head' },
            h('div', { class: 'thread-card-head-left' }, metaNode, outTag),
            closeBtn),
          h('div', { class: 'report-card-sent-inner flush-top' },
            h('div', { class: 'report-card-status' },
              h('span', { class: 'report-card-badge is-step', 'aria-hidden': 'true' }, keySvg()),
              h('span', { class: 'report-card-status-text', text: statusLabel })),
            h('h3', { class: 'report-card-title is-settled', text: rTitle }),
            scopeCopy,
            liveGrant ? buildCodeBoxNode(liveGrant) : null,
            rec.error
              ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: rec.error })
              : null,
            rec.grantMessage
              ? (isAlertMsg
                  ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: rec.grantMessage })
                  : h('p', { class: 'report-card-hint is-discover-note', text: rec.grantMessage }))
              : null,
            h('div', { class: 'report-card-actions' }, ...grantActions),
            liveGrant
              ? h('p', { class: 'report-card-waiting' },
                  h('span', { class: 'reply-visual-dot', 'aria-hidden': 'true' }),
                  h('span', { text: 'Waiting for GitHub… This card finishes on its own once you approve.' }))
              : null,
            footerItems.length ? h('div', { class: 'report-card-issue-row' }, ...footerItems) : null,
            ...sharedDetailsNodes))
        root.replaceChildren(card)
        return
      }

      delete root.dataset.grantState
      const pushedActions = []
      if (compareUrl) {
        pushedActions.push(
          h('a', {
            class: 'report-card-btn primary',
            href: compareUrl,
            target: '_blank',
            rel: 'noopener noreferrer',
            onclick: () => {
              rec.awaitingReturn = true
              rec.lastAutoCheckAt = 0
            },
          }, h('span', { text: 'Finish on GitHub' }), arrowSvg()),
        )
      }
      if (!compareFits && bodyText) {
        pushedActions.push(
          h('button', {
            class: 'report-card-copy-link',
            type: 'button',
            text: rec.copiedKey === 'body' ? 'Copied' : 'Copy what it says',
            onclick: (e) => { e.stopPropagation(); copyText(bodyText, 'body') },
          }),
        )
      }
      const fallbackNote = rec.data?.grant_note || (rec.grantStatus === 'fallback' ? rec.grantMessage : '')
      const canOfferGrant = Boolean(rec.data?.pr_app_configured) && rec.grantStatus !== 'fallback'
      const card = h('section', {
        class: 'thread-card report-card is-pushed',
        role: 'status',
        'aria-label': `One more step on GitHub: ${rTitle}`,
      },
        h('div', { class: 'thread-card-head' },
          h('div', { class: 'thread-card-head-left' }, metaNode, outTag),
          closeBtn),
        h('div', { class: 'report-card-sent-inner flush-top' },
          h('div', { class: 'report-card-status' },
            h('span', { class: 'report-card-badge is-step', 'aria-hidden': 'true' }, arrowSvg()),
            h('span', { class: 'report-card-status-text', text: 'One more step on GitHub' })),
          h('h3', { class: 'report-card-title is-settled', text: rTitle }),
          h('p', {
            class: 'report-card-hint is-pushed-hint',
            text: fallbackNote || (compareFits
              ? 'GitHub asks you to press a button there. Loam takes it from here.'
              : 'GitHub asks you to press a button there. Copy what it says below to paste it in — Loam takes it from here.'),
          }),
          rec.error
            ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: rec.error })
            : null,
          rec.discoverNote
            ? h('p', { class: 'report-card-hint is-discover-note', text: rec.discoverNote })
            : null,
          h('div', { class: 'report-card-actions' }, ...pushedActions),
          h('div', { class: 'report-card-issue-row' },
            h('button', {
              class: 'report-card-toggle report-card-check',
              type: 'button',
              disabled: Boolean(rec.busy),
              text: rec.busy === 'discover' ? 'Checking GitHub…' : 'Already pressed it? Check now',
              onclick: (e) => { e.stopPropagation(); doDiscover({ auto: false }) },
            }),
            canOfferGrant
              ? h('button', {
                  class: 'report-card-toggle report-card-grant-offer',
                  type: 'button',
                  disabled: Boolean(rec.busy),
                  text: rec.busy === 'grant_start' ? 'Getting code…' : 'Allow once to open automatically',
                  onclick: (e) => {
                    e.stopPropagation()
                    doGrantStart({ purpose: 'pr', reason: rec.data?.grant_expired ? 'expired' : 'missing' })
                  },
                })
              : null,
            detailsBtn),
          ...sharedDetailsNodes))
      root.replaceChildren(card)
      return
    }

    delete root.dataset.grantState

    if (mode === 'sent') {
      const report = rec.data?.report || null
      const kindCode = report?.kind || rec.data?.report_kind || rec.state?.report_kind || ''
      const isPr = kindCode === 'pr'
      const isUpdated = Boolean(rec.data?.updated || rec.state?.updated)
      const issueUrl = safeGithubUrl(rec.data?.pr_url || rec.data?.issue_url || rec.state?.pr_url || rec.state?.issue_url)
      const repoName = rec.data?.repo || report?.repo || rec.state?.repo || 'loamhq/loam'
      const issueNum = rec.data?.pr_number || rec.data?.issue_number || rec.state?.pr_number || rec.state?.issue_number || null
      const rTitle = report?.title || rec.data?.report_title || rec.state?.report_title || title || (isPr ? 'Offer to Loam’s makers' : 'Report')
      const rKind = !isPr ? (KIND_LABELS[kindCode] || '') : ''
      const bodyText = typeof report?.body === 'string' ? report.body : ''
      const diffText = isPr && typeof report?.diff === 'string' ? report.diff : ''
      const files = isPr && Array.isArray(report?.files) ? report.files : []
      const signoffLine = isPr && report?.signoff ? report.signoff : ''
      const replyRes = rec.data?.reply_result || rec.state?.reply || null
      const statusText = isPr
        ? (isUpdated ? 'Update sent to Loam’s makers' : 'Sent to Loam’s makers')
        : 'Sent to Loam’s makers'
      const followupText = isPr
        ? 'Loam will tell you when they reply.'
        : 'Loam will let you know when a maker replies or a release fixes it.'
      const card = h('section', {
        class: `thread-card report-card is-sent${isPr ? ' is-sent-pr' : ''}`,
        role: 'status',
        'aria-label': `${statusText}: ${rTitle}`,
      },
        h('div', { class: 'report-card-sent-inner' },
          h('div', { class: 'report-card-status' },
            h('span', { class: 'report-card-badge', 'aria-hidden': 'true' }, checkSvg()),
            h('span', { class: 'report-card-status-text', text: statusText }),
            rKind ? h('span', { class: 'report-card-kind-sep', text: `· ${rKind}` }) : null),
          h('h3', { class: 'report-card-title is-settled', text: rTitle }),
          h('div', { class: 'report-card-issue-row' },
            issueUrl
              ? h('a', {
                  class: 'report-card-issue-link',
                  href: issueUrl,
                  target: '_blank',
                  rel: 'noopener noreferrer',
                  title: isPr ? issueShortLabel(repoName, issueNum, issueUrl) : undefined,
                }, h('span', { text: isPr ? 'See it on GitHub' : issueShortLabel(repoName, issueNum, issueUrl) }), arrowSvg())
              : h('span', { class: 'report-card-meta', text: repoName }),
            (bodyText || diffText || (isPr && signoffLine))
              ? h('button', {
                  class: 'report-card-toggle',
                  type: 'button',
                  'aria-expanded': String(rec.sentExpanded),
                  text: rec.sentExpanded ? (isPr ? 'Hide details' : 'Hide text') : 'Show what was sent',
                  onclick: (e) => {
                    e.stopPropagation()
                    rec.sentExpanded = !rec.sentExpanded
                    render()
                  },
                })
              : null),
          replyRes?.state === 'posted'
            ? (() => {
                const replyUrl = safeGithubUrl(replyRes.url || '')
                return h('p', { class: 'report-card-followup is-reply-posted' },
                  replyUrl
                    ? h('a', {
                        class: 'report-card-toggle report-card-fallback-link',
                        href: replyUrl,
                        target: '_blank',
                        rel: 'noopener noreferrer',
                      }, h('span', { text: 'Reply posted on GitHub' }), arrowSvg())
                    : 'Reply posted on GitHub.')
              })()
            : null,
          replyRes?.state === 'manual' && ((liveGrant && liveGrant.purpose === 'reply') || (rec.grantPurpose === 'reply' && rec.grantStatus && rec.grantStatus !== 'pending'))
            ? (() => {
                const acct = liveGrant?.account || report?.account || ''
                const gReason = rec.grantReason || liveGrant?.reason || replyRes?.grant_reason || 'missing'
                const isAlert = rec.grantStatus === 'wrong_account' || rec.grantStatus === 'error'
                return h('div', { class: 'report-card-grant-inline' },
                  h('p', { class: 'report-card-grant-inline-copy' },
                    'Your updated change is on GitHub. Allow Loam once to post your reply in your name',
                    ...(acct ? [' (', h('strong', { text: `@${acct}` }), ')'] : []),
                    '; nothing else — or copy it below.'),
                  liveGrant ? buildCodeBoxNode(liveGrant) : null,
                  rec.grantMessage
                    ? (isAlert
                        ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: rec.grantMessage })
                        : h('p', { class: 'report-card-hint is-discover-note', text: rec.grantMessage }))
                    : null,
                  h('div', { class: 'report-card-actions' },
                    liveGrant
                      ? h('a', {
                          class: 'report-card-btn primary',
                          href: liveGrant.verification_uri,
                          target: '_blank',
                          rel: 'noopener noreferrer',
                          onclick: () => { rec.awaitingReturn = true },
                        }, h('span', { text: 'Open GitHub to allow' }), arrowSvg())
                      : h('button', {
                          class: 'report-card-btn primary',
                          type: 'button',
                          disabled: Boolean(rec.busy),
                          text: rec.busy === 'grant_start' ? 'Getting code…' : 'Get a new code',
                          onclick: (e) => { e.stopPropagation(); doGrantStart({ purpose: 'reply', forceNew: true, reason: gReason }) },
                        }),
                    liveGrant
                      ? h('button', {
                          class: 'report-card-btn',
                          type: 'button',
                          disabled: Boolean(rec.busy),
                          text: rec.busy === 'grant_cancel' ? 'Cancelling…' : 'Cancel',
                          onclick: (e) => { e.stopPropagation(); doGrantCancel() },
                        })
                      : null),
                  liveGrant
                    ? h('p', { class: 'report-card-waiting' },
                        h('span', { class: 'reply-visual-dot', 'aria-hidden': 'true' }),
                        h('span', { text: 'Waiting for GitHub… Your reply posts automatically once you approve.' }))
                    : null)
              })()
            : null,
          replyRes?.state === 'manual' && replyRes.text
            ? h('div', { class: 'report-card-preview is-sent-preview' },
                h('div', { class: 'report-card-preview-bar' },
                  h('span', { class: 'report-card-preview-label', text: 'Reply to paste on GitHub' }),
                  h('div', { class: 'report-card-preview-bar-actions' },
                    !liveGrant && rec.data?.pr_app_configured && replyRes.needs_grant
                      ? h('button', {
                          class: 'report-card-copy',
                          type: 'button',
                          disabled: Boolean(rec.busy),
                          text: rec.busy === 'grant_start' ? 'Getting code…' : 'Allow once to post',
                          onclick: (e) => {
                            e.stopPropagation()
                            doGrantStart({ purpose: 'reply', reason: replyRes.grant_reason || 'missing' })
                          },
                        })
                      : null,
                    h('button', {
                      class: 'report-card-copy',
                      type: 'button',
                      text: rec.copiedKey === 'reply' ? 'Copied' : 'Copy reply',
                      onclick: (e) => { e.stopPropagation(); copyText(replyRes.text, 'reply') },
                    }))),
                renderMarkdownNode(replyRes.text, true))
            : null,
          rec.sentExpanded && bodyText
            ? (isPr
                ? h('div', { class: 'report-card-preview is-sent-preview' },
                    h('div', { class: 'report-card-preview-bar' },
                      h('span', { class: 'report-card-preview-label', text: 'What it says' }),
                      h('button', {
                        class: 'report-card-copy',
                        type: 'button',
                        text: rec.copiedKey === 'body' ? 'Copied' : 'Copy',
                        onclick: (e) => { e.stopPropagation(); copyText(bodyText, 'body') },
                      })),
                    renderMarkdownNode(bodyText, true))
                : h('div', { class: 'report-card-preview is-sent-preview' },
                    h('div', { class: 'report-card-body is-expanded', text: bodyText })))
            : null,
          rec.sentExpanded && diffText
            ? buildChangesBox({
                diffText,
                files,
                commits: Array.isArray(report?.commits) ? report.commits : [],
                githubCommits: report?.github_commits,
                githubFiles: report?.github_files,
                reportTitle: rTitle,
                expanded: true,
                collapsible: false,
                isSent: true,
              })
            : null,
          rec.sentExpanded && isPr
            ? buildPrDetailsNode({
                repoName,
                baseBranch: report?.base_branch || 'main',
                baseLabel: report?.base_label || '',
                issueNum,
                forkRepo: rec.data?.fork_repo || report?.fork_repo || '',
                headBranch: rec.data?.head_branch || report?.head_branch || '',
                signoffLine,
                signoffNote: report?.signoff_note,
                agreementLine: report?.agreement || '',
                agreementVersion: report?.agreement_version || (report?.agreement ? (rec.data?.agreement_version || '1.0') : ''),
                agreementUrl: report?.agreement_url || rec.data?.agreement_url || '',
                agreementNote: report?.agreement_note || '',
                standalone: true,
              })
            : null,
          h('p', {
            class: 'report-card-followup',
            text: followupText,
          })))
      root.replaceChildren(card)
      return
    }

    if (mode === 'declined') {
      const report = rec.data?.report || null
      const isPr = (report?.kind || rec.data?.report_kind || rec.state?.report_kind) === 'pr'
      const rTitle = report?.title || rec.data?.report_title || rec.state?.report_title || ''
      const effTopic = rec.data?.topic || rec.state?.topic || topic || ''
      const sub = effTopic
        ? (isPr ? 'Won’t offer this again. Your change stays on this install.' : 'Won’t offer this again.')
        : (isPr ? 'Draft kept locally. Your change stays on this install.' : 'Draft kept locally.')
      root.replaceChildren(
        h('section', {
          class: 'thread-card-aside report-card-declined',
          role: 'status',
          'aria-label': rTitle ? `Not sent: ${rTitle}` : 'Report not sent',
        },
          h('span', { class: 'report-card-declined-mark', 'aria-hidden': 'true', text: '—' }),
          h('div', { class: 'report-card-declined-copy' },
            h('div', { class: 'report-card-declined-line' },
              h('span', { class: 'report-card-declined-head', text: 'Not sent' }),
              rTitle ? h('span', { class: 'report-card-declined-title', text: ` · ${rTitle}` }) : null),
            h('div', {
              class: 'report-card-declined-sub',
              text: sub,
            }))),
      )
      return
    }

    if (mode === 'missing') {
      root.replaceChildren(
        h('div', { class: 'thread-card-aside stale' }, 'Report draft is no longer saved on this install.'),
      )
      return
    }

    if (mode === 'load-error') {
      root.replaceChildren(
        h('div', { class: 'thread-card-aside stale' },
          `${rec.loadError} `,
          h('button', {
            class: 'thread-card-reopen',
            type: 'button',
            text: 'Try again',
            onclick: (e) => { e.stopPropagation(); loadDraft({ force: true }) },
          })),
      )
      return
    }

    if (mode === 'loading') {
      root.replaceChildren(
        h('section', { class: 'thread-card report-card is-loading', role: 'status', 'aria-label': 'Loading report preview' },
          h('div', { class: 'report-card-loading-line' },
            h('span', { class: 'reply-visual-dot', 'aria-hidden': 'true' }),
            h('span', { text: 'Loading report preview…' }))),
      )
      return
    }

    // mode === 'open'
    const report = rec.data.report
    if (report.kind === 'pr') {
      const repoName = report.repo || 'loamhq/loam'
      const baseBranch = report.base_branch || 'main'
      const baseLabel = report.base_label || ''
      const updatesPr = report.updates_pr || null
      const connected = Boolean(report.github_connected && report.signoff && report.account)
      const nowConnected = Boolean(rec.data.github_now_connected)
      const nowLogin = rec.data.github_now_login || ''
      const branchMoved = Boolean(rec.data.branch_moved)
      const accountChanged = Boolean(rec.data.account_changed)
      const agreementChanged = Boolean(rec.data.agreement_changed)
      const ancestryInvalid = Boolean(rec.data.ancestry_invalid)
      const ancestryReason = rec.data.ancestry_invalid_reason || ''
      const repoChanged = Boolean(rec.data.repo_changed || rec.data.relay_changed)
      const blocked = branchMoved || accountChanged || agreementChanged || ancestryInvalid || repoChanged || rec.errorCode === 'privacy' || rec.errorCode === 'branch_moved' || rec.errorCode === 'account_changed' || rec.errorCode === 'agreement_changed' || rec.errorCode === 'foreign_ancestry'
      const canSend = connected && !blocked
      const commits = Array.isArray(report.commits) ? report.commits : []
      const files = Array.isArray(report.files) ? report.files : []
      const forkRepo = report.fork_repo || ''
      const headBranch = report.head_branch || ''
      const willFork = Boolean(report.will_create_fork && connected && !updatesPr)
      const ownerName = signerName(report)

      const metaNode = buildContextNode()
      const outBtn = h('button', {
        class: 'thread-card-out',
        type: 'button',
        'aria-expanded': String(rec.popOpen),
        'aria-controls': popId,
        onclick: (e) => {
          e.stopPropagation()
          rec.popOpen = !rec.popOpen
          render()
        },
      }, arrowSvg(), h('span', { text: 'Leaves Loam' }))
      const popNode = h('div', {
        class: 'thread-card-pop',
        id: popId,
        role: 'region',
        'aria-label': 'Where this offer goes',
        hidden: !rec.popOpen,
      },
        h('div', { class: 'thread-card-pop-main' },
          ...(connected
            ? [
                updatesPr
                  ? 'When you tap Send, this update is sent to '
                  : 'When you tap Send, this change and description are sent to ',
                h('strong', { text: 'github.com' }),
                ' under ',
                h('strong', { text: `@${report.account}` }),
                updatesPr
                  ? ' for your open offer to Loam’s makers.'
                  : ' for Loam’s makers to review.',
              ]
            : [
                'Offering this under your name sends it publicly to ',
                h('strong', { text: 'github.com' }),
                ' for Loam’s makers to review. Connect GitHub first.',
              ])),
        h('small', {
          text: willFork
            ? `The first time, GitHub makes a public copy of Loam under @${report.account}. Nothing leaves your Loam until you tap Send.`
            : 'Nothing leaves your Loam until you tap Send.',
        }))
      const closeBtn = rec.canClose
        ? h('button', {
            class: 'thread-card-close',
            type: 'button',
            disabled: Boolean(rec.busy),
            'aria-label': 'Close for now',
            title: 'Close for now',
            onclick: (e) => { e.stopPropagation(); doClose() },
          }, h('span', { 'aria-hidden': 'true', text: '×' }))
        : null
      const headNode = h('div', { class: 'thread-card-head' },
        h('div', { class: 'thread-card-head-left' }, metaNode, outBtn),
        closeBtn)

      const subtitleText = connected
        ? (updatesPr
            ? `Updates your offer on GitHub, from your account @${report.account}.`
            : `Goes to Loam on GitHub, from your account @${report.account}.`)
        : (nowConnected
            ? `Goes to Loam on GitHub, from your account @${nowLogin}.`
            : 'Goes to Loam on GitHub under your name.')

      const descEl = renderMarkdownNode(report.body || '', rec.expanded)
      const descWrap = h('div', {
        class: `report-card-preview${rec.expanded ? ' is-expanded' : ''}${rec.overflows && !rec.expanded ? ' has-overflow' : ''}`,
      },
        h('div', { class: 'report-card-preview-bar' },
          h('span', { class: 'report-card-preview-label', text: 'What it says' }),
          h('button', {
            class: 'report-card-copy',
            type: 'button',
            text: rec.copiedKey === 'body' ? 'Copied' : 'Copy',
            onclick: (e) => { e.stopPropagation(); copyText(report.body || '', 'body') },
          })),
        h('div', { class: 'report-card-body-clip' }, descEl),
        h('button', {
          class: 'report-card-expand',
          type: 'button',
          hidden: !rec.overflows && !rec.expanded,
          'aria-expanded': String(rec.expanded),
          text: rec.expanded ? 'Show less' : 'Show all',
          onclick: (e) => {
            e.stopPropagation()
            rec.expanded = !rec.expanded
            render()
          },
        }))

      const diffWrap = buildChangesBox({
        diffText: report.diff || '',
        files,
        commits,
        githubCommits: report.github_commits,
        githubFiles: report.github_files,
        reportTitle: report.title || '',
        expanded: rec.diffExpanded,
        collapsible: true,
        isSent: false,
      })

      const replyWrap = report.reply
        ? h('div', { class: 'report-card-preview' },
            h('div', { class: 'report-card-preview-bar' },
              h('span', { class: 'report-card-preview-label', text: 'Reply to the makers' }),
              h('button', {
                class: 'report-card-copy',
                type: 'button',
                text: rec.copiedKey === 'reply' ? 'Copied' : 'Copy',
                onclick: (e) => { e.stopPropagation(); copyText(report.reply || '', 'reply') },
              })),
            renderMarkdownNode(report.reply, true))
        : null

      const firstTimeNote = willFork
        ? h('p', {
            class: 'report-card-fork-note',
            text: 'The first time, GitHub makes a public copy of Loam under your account. That is how GitHub takes contributions.',
          })
        : null

      const agrVersion = report.agreement_version || rec.data.agreement_version || '1.0'
      const agrDate = report.agreement_date || rec.data.agreement_date || ''
      const agrUrl = report.agreement_url || rec.data.agreement_url || `https://github.com/${repoName}/blob/${baseBranch}/CLA.md`
      const agrText = rec.data.agreement_text || report.agreement_text || ''
      const agreementToggle = h('button', {
        class: 'report-card-details-toggle report-card-agreement-toggle',
        type: 'button',
        'aria-expanded': String(rec.agreementOpen),
        'aria-controls': agreementId,
        text: rec.agreementOpen ? 'Hide agreement' : 'Read the agreement',
        onclick: (e) => {
          e.stopPropagation()
          rec.agreementOpen = !rec.agreementOpen
          render()
        },
      })
      const agreementPanel = rec.agreementOpen
        ? buildAgreementPanel({
            version: agrVersion,
            date: agrDate,
            url: agrUrl,
            text: agrText,
          })
        : null

      const detailsToggle = h('button', {
        class: 'report-card-details-toggle',
        type: 'button',
        'aria-expanded': String(rec.detailsOpen),
        'aria-controls': detailsId,
        text: rec.detailsOpen ? 'Hide details' : 'Details',
        onclick: (e) => {
          e.stopPropagation()
          rec.detailsOpen = !rec.detailsOpen
          render()
        },
      })
      const detailsPanel = rec.detailsOpen
        ? buildPrDetailsNode({
            repoName,
            baseBranch,
            baseLabel,
            updatesPr,
            forkRepo,
            headBranch,
            signoffLine: connected ? report.signoff : '',
            signoffNote: report.signoff_note,
            agreementLine: connected ? (report.agreement || '') : '',
            agreementVersion: agrVersion,
            agreementUrl: agrUrl,
            agreementNote: report.agreement_note || '',
          })
        : null

      const agreeLinks = h('div', { class: 'report-card-agree-links' },
        agreementToggle,
        detailsToggle)

      const agreeNode = connected
        ? h('div', { class: 'report-card-agree' },
            h('p', { class: 'report-card-agree-text' },
              'By tapping Send, you put your name (',
              h('strong', { text: ownerName }),
              ') on this change, confirm it is yours to share, keep ownership of it, and give Loam’s owner the right to ship it under Loam’s open licence or other terms later.'),
            agreeLinks,
            agreementPanel,
            detailsPanel)
        : h('div', { class: 'report-card-agree is-disconnected' },
            h('p', { class: 'report-card-agree-text' },
              h('strong', {
                text: nowConnected
                  ? `GitHub is connected as @${nowLogin}.`
                  : 'Sending this under your name needs a GitHub account.',
              })),
            h('p', {
              class: 'report-card-agree-sub',
              text: nowConnected
                ? 'Ask your agent for a fresh card so your name is included before sending.'
                : 'Without one, you can still ask your agent to send this fix as a report.',
            }),
            agreeLinks,
            agreementPanel,
            detailsPanel)

      const alertText = rec.error
        || (branchMoved ? 'This change was edited after this card was made. Ask your agent for a fresh card before sending.' : '')
        || (accountChanged ? 'Your connected GitHub account changed after this card was made. Ask your agent for a fresh card.' : '')
        || (agreementChanged ? 'This offer was prepared before the current contributor agreement. Ask your agent for a fresh card before sending.' : '')
        || (ancestryInvalid ? (ancestryReason || 'This offer would include extra local commits from this install. Ask your agent for a fresh card before sending.') : '')
        || (repoChanged ? 'The destination changed after this card was made. Ask your agent for a fresh card.' : '')

      const actions = []
      if (connected) {
        actions.push(
          h('button', {
            class: 'report-card-btn primary',
            type: 'button',
            disabled: Boolean(rec.busy) || !canSend,
            text: rec.busy === 'send'
              ? 'Sending…'
              : (rec.error && canSend ? 'Try again' : (updatesPr ? 'Send update' : 'Send')),
            onclick: (e) => { e.stopPropagation(); doSend() },
          }),
        )
        actions.push(
          h('button', {
            class: 'report-card-btn',
            type: 'button',
            disabled: Boolean(rec.busy),
            text: rec.busy === 'decline' ? 'Saving…' : 'Not now',
            onclick: (e) => { e.stopPropagation(); doDecline() },
          }),
        )
        if (rec.forkUrl) {
          actions.push(
            h('a', {
              class: 'report-card-gh is-emphasized',
              href: rec.forkUrl,
              target: '_blank',
              rel: 'noopener noreferrer',
            }, h('span', { text: 'Create copy on GitHub' }), arrowSvg()),
          )
        }
      } else {
        if (!nowConnected && rec.onOpenGithub) {
          actions.push(
            h('button', {
              class: 'report-card-btn primary',
              type: 'button',
              disabled: Boolean(rec.busy),
              text: 'Connect GitHub',
              onclick: (e) => { e.stopPropagation(); rec.onOpenGithub() },
            }),
          )
        }
        actions.push(
          h('button', {
            class: 'report-card-btn',
            type: 'button',
            disabled: Boolean(rec.busy),
            text: rec.busy === 'decline' ? 'Saving…' : 'Not now',
            onclick: (e) => { e.stopPropagation(); doDecline() },
          }),
        )
      }

      const inner = h('div', { class: 'report-card-inner flush-top' },
        h('p', {
          class: 'report-card-kicker',
          text: updatesPr ? 'Update your offer to Loam’s makers' : 'Offer to Loam’s makers',
        }),
        h('h3', { class: 'report-card-title', text: report.title || 'Untitled offer' }),
        h('p', { class: 'report-card-meta', text: subtitleText }),
        firstTimeNote,
        descWrap,
        replyWrap,
        diffWrap,
        h('p', { class: 'report-card-scrub' },
          h('span', { class: 'report-card-dot', 'aria-hidden': 'true', text: '●' }),
          h('span', { text: formatRemoved(report.removed) })),
        agreeNode,
        alertText
          ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: alertText })
          : null,
        h('div', { class: 'report-card-actions' }, ...actions))

      const animateIn = !rec.enteredOpen
      rec.enteredOpen = true
      const card = h('section', {
        class: `thread-card report-card report-card-pr${animateIn ? ' thread-card-ready' : ''}`,
        'aria-label': `Offer to Loam’s makers: ${report.title || 'Untitled offer'}`,
      }, headNode, popNode, inner)

      root.replaceChildren(card)
      measureOverflow(descEl, descWrap, 'overflows', 'expanded')
      return
    }

    const kindWord = KIND_LABELS[report.kind] || 'Report'
    const repoName = report.repo || 'loamhq/loam'
    const hasRelay = Boolean(report.relay)
    const relayHost = rec.data.relay_host || ''
    const relayChanged = Boolean(rec.data.relay_changed)
    const canSendRelay = hasRelay && !relayChanged && rec.errorCode !== 'privacy'
    const githubUrl = safeGithubUrl(report.url)
    const fits = report.fits !== false
    const labelsText = hasRelay ? `${report.label || report.kind}, sent-from-Loam` : (report.label || report.kind)
    const metaText = hasRelay
      ? `${repoName} · ${labelsText} · no account needed`
      : `${repoName} · ${labelsText} · opens GitHub`
    const showCopy = !fits || rec.fallbackGithub || !hasRelay

    const metaNode = buildContextNode()
    let outBtn = null
    let popNode = null
    if (hasRelay && relayHost) {
      outBtn = h('button', {
        class: 'thread-card-out',
        type: 'button',
        'aria-expanded': String(rec.popOpen),
        'aria-controls': popId,
        onclick: (e) => {
          e.stopPropagation()
          rec.popOpen = !rec.popOpen
          render()
        },
      }, arrowSvg(), h('span', { text: 'Leaves Loam' }))
      popNode = h('div', {
        class: 'thread-card-pop',
        id: popId,
        role: 'region',
        'aria-label': 'Where this report goes',
        hidden: !rec.popOpen,
      },
        h('div', { class: 'thread-card-pop-main' },
          'When you tap Send, the exact scrubbed text below goes to ',
          h('strong', { text: relayHost }),
          ' to open a public issue on ',
          h('strong', { text: repoName }),
          '.'),
        h('small', {
          text: 'Filed by Loam’s bot with a random install ID for rate limiting — no GitHub account needed. Nothing leaves your Loam until you tap Send.',
        }))
    }

    const hasTopBar = Boolean(outBtn || metaNode)
    const closeBtn = rec.canClose
      ? h('button', {
          class: `thread-card-close${hasTopBar ? '' : ' floating'}`,
          type: 'button',
          disabled: Boolean(rec.busy),
          'aria-label': 'Close for now',
          title: 'Close for now',
          onclick: (e) => { e.stopPropagation(); doClose() },
        }, h('span', { 'aria-hidden': 'true', text: '×' }))
      : null

    const headNode = hasTopBar
      ? h('div', { class: 'thread-card-head' },
          h('div', { class: 'thread-card-head-left' }, metaNode, outBtn),
          closeBtn)
      : null

    const preEl = h('div', {
      class: `report-card-body${rec.expanded ? ' is-expanded' : ''}`,
      text: report.body || '',
    })
    const previewWrap = h('div', {
      class: `report-card-preview${rec.expanded ? ' is-expanded' : ''}${rec.overflows && !rec.expanded ? ' has-overflow' : ''}`,
    },
      h('div', { class: 'report-card-preview-bar' },
        h('span', { class: 'report-card-preview-label', text: 'Exact text to be sent' }),
        showCopy
          ? h('button', {
              class: 'report-card-copy',
              type: 'button',
              text: rec.copiedKey === 'body' ? 'Copied' : 'Copy text',
              onclick: (e) => { e.stopPropagation(); copyText(report.body || '', 'body') },
            })
          : null),
      h('div', { class: 'report-card-body-clip' }, preEl),
      h('button', {
        class: 'report-card-expand',
        type: 'button',
        hidden: !rec.overflows && !rec.expanded,
        'aria-expanded': String(rec.expanded),
        text: rec.expanded ? 'Show less' : 'Show full report',
        onclick: (e) => {
          e.stopPropagation()
          rec.expanded = !rec.expanded
          render()
        },
      }))

    const alertText = rec.error || (relayChanged
      ? 'The report destination changed since this draft was saved. Ask your agent for a fresh preview, or file it on GitHub.'
      : '')

    const actions = []
    if (hasRelay) {
      actions.push(
        h('button', {
          class: 'report-card-btn primary',
          type: 'button',
          disabled: Boolean(rec.busy) || !canSendRelay,
          text: rec.busy === 'send' ? 'Sending…' : (rec.error && canSendRelay ? 'Try again' : 'Send'),
          onclick: (e) => { e.stopPropagation(); doSend() },
        }),
      )
      actions.push(
        h('button', {
          class: 'report-card-btn',
          type: 'button',
          disabled: Boolean(rec.busy),
          text: rec.busy === 'decline' ? 'Saving…' : 'Not now',
          onclick: (e) => { e.stopPropagation(); doDecline() },
        }),
      )
      if (githubUrl) {
        actions.push(
          h('a', {
            class: `report-card-gh${rec.fallbackGithub || relayChanged ? ' is-emphasized' : ''}`,
            href: githubUrl,
            target: '_blank',
            rel: 'noopener noreferrer',
          }, h('span', { text: 'File on GitHub' }), arrowSvg()),
        )
      }
    } else {
      if (githubUrl) {
        actions.push(
          h('a', {
            class: 'report-card-btn primary',
            href: githubUrl,
            target: '_blank',
            rel: 'noopener noreferrer',
          }, h('span', { text: 'Open on GitHub' }), arrowSvg()),
        )
      }
      actions.push(
        h('button', {
          class: 'report-card-btn',
          type: 'button',
          disabled: Boolean(rec.busy),
          text: rec.busy === 'decline' ? 'Saving…' : 'Not now',
          onclick: (e) => { e.stopPropagation(); doDecline() },
        }),
      )
    }

    const inner = h('div', { class: `report-card-inner${hasTopBar ? ' flush-top' : ' inset-close'}` },
      h('p', { class: 'report-card-kicker', text: `Report to Loam’s makers · ${kindWord}` }),
      h('h3', { class: 'report-card-title', text: report.title || 'Untitled report' }),
      h('p', { class: 'report-card-meta', text: metaText }),
      previewWrap,
      h('p', { class: 'report-card-scrub' },
        h('span', { class: 'report-card-dot', 'aria-hidden': 'true', text: '●' }),
        h('span', { text: formatRemoved(report.removed) })),
      !hasRelay
        ? h('p', {
            class: 'report-card-hint',
            text: fits
              ? 'Account-free sending isn’t turned on here. Opens filled in on GitHub — nothing is filed until you press Submit.'
              : 'Account-free sending isn’t turned on here, and this draft is too long for a URL. Copy the text above, then paste it on GitHub.',
          })
        : (!fits && rec.fallbackGithub
            ? h('p', {
                class: 'report-card-hint',
                text: 'This draft is too long for a prefilled GitHub URL. Copy the text above, then paste it into the form.',
              })
            : null),
      alertText
        ? h('div', { class: 'report-card-error', role: 'alert', 'data-error-handoff': 'skip', text: alertText })
        : null,
      h('div', { class: 'report-card-actions' }, ...actions))

    const animateIn = !rec.enteredOpen
    rec.enteredOpen = true
    const card = h('section', {
      class: `thread-card report-card${animateIn ? ' thread-card-ready' : ''}`,
      'aria-label': `Send report: ${report.title || 'Report to Loam’s makers'}`,
    },
      headNode || closeBtn,
      popNode,
      inner)

    root.replaceChildren(card)
    measureOverflow(preEl, previewWrap)
  }

  render()
  if (rec.api && rec.basePath) {
    // Load draft even when already settled so "Show what was sent" works on reload;
    // when card_states already holds the settled status, the UI stays settled with no flash.
    loadDraft()
  }

  return {
    cardId,
    root,
    stub: kept(root),
    prepareReconnect() {},
    sync({ state: nextState, api: nextApi, basePath: nextBasePath, onStateChange: nextCb, onOpenThread: nextOpen, onOpenGithub: nextGh } = {}) {
      const pathChanged = nextBasePath !== undefined && nextBasePath !== rec.basePath
      if (nextApi !== undefined) rec.api = nextApi
      if (nextBasePath !== undefined) rec.basePath = nextBasePath
      if (nextCb !== undefined) rec.onStateChange = nextCb
      if (nextOpen !== undefined) rec.onOpenThread = nextOpen
      if (nextGh !== undefined) rec.onOpenGithub = nextGh
      if (nextState !== undefined) {
        const merged = nextState ? { ...nextState } : { status: 'open' }
        rec.state = merged
        if (merged.status === 'answered' && merged.kind === 'report_sent' && rec.data) {
          const replyPosted = merged.reply?.state === 'posted'
          const keepReplyFlow = Boolean(merged.updated && rec.data.device_grant?.purpose === 'reply' && !replyPosted)
          if (!keepReplyFlow) {
            stopGrantPoll()
            rec.grantStatus = ''
            rec.grantMessage = ''
          }
          rec.data = {
            ...rec.data,
            state: 'sent',
            issue_url: merged.issue_url || rec.data.issue_url,
            issue_number: merged.issue_number || rec.data.issue_number,
            pr_url: merged.pr_url || rec.data.pr_url,
            pr_number: merged.pr_number || rec.data.pr_number,
            updated: merged.updated !== undefined ? Boolean(merged.updated) : rec.data.updated,
            ...(merged.reply ? { reply_result: merged.reply } : {}),
            ...(!keepReplyFlow ? { device_grant: null, grant_required: false } : {}),
            repo: merged.repo || rec.data.repo,
          }
        } else if (merged.status === 'answered' && merged.kind === 'report_declined' && rec.data) {
          stopGrantPoll()
          rec.data = { ...rec.data, state: 'declined', topic: merged.topic || rec.data.topic }
        }
      }
      render()
      if ((pathChanged || !rec.loaded) && rec.api && rec.basePath) {
        loadDraft({ force: pathChanged })
      }
    },
    destroy() {
      rec.destroyed = true
      stopGrantPoll()
      syncReturnWatch(false)
      clearTimeout(rec.copyTimer)
      clearTimeout(rec.retryTimer)
    },
  }
}
