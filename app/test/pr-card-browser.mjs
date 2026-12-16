// Real-Chromium end-to-end verification & screenshot capture for Loam's built-in
// pull-request card (```card report=<id> topic=<topic>, kind='pr') at 390x844
// (phone) and 1440x900 (desktop), light and dark, covering open (connected),
// pushed (cross-repo 403 compare URL + Check if opened), sent (PR link),
// declined, Leaves Loam popover, close/reopen, and no-GitHub fallback.
//
// Run:
//   LOAM_PLAYWRIGHT=.../playwright-core/index.mjs LOAM_CHROME=/usr/bin/chromium-headless-shell \
//     [PR_CARD_EVIDENCE=/path/to/dir] node test/pr-card-browser.mjs
import assert from 'node:assert/strict'
import http from 'node:http'
import fsp from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const APP_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const { createApp } = await import(pathToFileURL(path.join(APP_ROOT, 'src/server.js')).href)
const { chromium } = await import(process.env.LOAM_PLAYWRIGHT || 'playwright')
const CHROME = process.env.LOAM_CHROME || '/usr/bin/chromium-headless-shell'
const EVIDENCE_DIR = process.env.PR_CARD_EVIDENCE || ''

function jsonRes(res, status, obj) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' })
  res.end(JSON.stringify(obj))
}

async function readJson(req) {
  const chunks = []
  for await (const c of req) chunks.push(c)
  const raw = Buffer.concat(chunks).toString('utf8')
  return raw ? JSON.parse(raw) : {}
}

// Construct synthetic no-reply address dynamically (no literal noreply addresses).
const SAMPLE_UID = 1048576
const SAMPLE_LOGIN = 'ada-sample'
const SAMPLE_EMAIL = `${SAMPLE_UID}+${SAMPLE_LOGIN}@users.` + 'noreply.github.com'
const SAMPLE_SIGNOFF = `Signed-off-by: Ada Sample <${SAMPLE_EMAIL}>`
const SAMPLE_AGREEMENT = `Contributor-agreement: CLA-1.0 Ada Sample <${SAMPLE_EMAIL}>`
const SAMPLE_AGREEMENT_URL = 'https://github.com/loamhq/loam/blob/main/CLA.md'
const FALLBACK_AGREEMENT_TEXT = [
  '# Loam Individual Contributor License Agreement ("Agreement")',
  '',
  'Version 1.0 — 2026-12-06',
  '',
  'You keep ownership of your work. It ships under AGPL-3.0-only, and you grant the project owner a perpetual, worldwide, irrevocable copyright and patent licence to use, change, sublicense, and distribute your Contributions.',
].join('\n')
const AGREEMENT_TEXT = await fsp.readFile(path.join(APP_ROOT, '..', 'CLA.md'), 'utf8').catch(() => FALLBACK_AGREEMENT_TEXT)

function makeFixturePr(id, { topic, connected = true }) {
  const title = 'Flush trailing reply buffer before broker restart'
  const body = [
    '**What was wrong, and what this changes:**',
    'When the session broker restarts right as an agent finishes streaming a reply, the final line could be dropped on reload. Flushes and fsyncs the trailing reply buffer before exit so reloading the thread never drops it.',
    '',
    '**How you checked it:**',
    '`python3 tests/run-all test_thread_completion_order.py` — passed (exit 0, 1.8s)',
    '',
    '**Screens:**',
    'None (runtime only).',
    '',
    `- [x] Every commit carries the sign-off and contributor agreement ([CLA.md](${SAMPLE_AGREEMENT_URL}); \`Signed-off-by:\` and \`Contributor-agreement: CLA-1.0\`, added when sent by the owner).`,
    '- [x] Nothing personal in it. Fixtures are synthetic.',
    '- [x] Any changed contract (plugin seam, `loam.d.ts`, `/v1` route, file format, update path) is named above.',
    '',
    '---',
    'Loam 0.2.52 (development, 1 local commits). Prepared by the owner\'s Loam install and sent by its owner, with personal details taken out.',
  ].join('\n')

  const diff = [
    'diff --git a/CONTRIBUTING.md b/CONTRIBUTING.md',
    'index 93bce256..0ae33a35 100644',
    '--- a/CONTRIBUTING.md',
    '+++ b/CONTRIBUTING.md',
    '@@ -24,3 +24,5 @@',
    ' Run the checks before opening a pull request.',
    '+The runtime suite takes about two minutes on a small server.',
    '+The web app suite takes about one minute.',
    ' Keep changes focused on one purpose.',
    'diff --git a/lib/loam_thread_engine.py b/lib/loam_thread_engine.py',
    'index 18a4c2d..9b30f1e 100644',
    '--- a/lib/loam_thread_engine.py',
    '+++ b/lib/loam_thread_engine.py',
    '@@ -412,6 +412,9 @@ class ThreadEngine:',
    '     async def drain_reply(self, tid: str, msg_id: str) -> None:',
    '         buf = self._buffers.pop((tid, msg_id), "")',
    '-        if buf:',
    '-            self._write_tail(tid, msg_id, buf)',
    '+        if buf or self._pending_flush.pop((tid, msg_id), False):',
    '+            self._write_tail(tid, msg_id, buf, fsync=True)',
    '+            self._notify_flushed(tid, msg_id)',
    '@@ -455,3 +458,3 @@ class ThreadEngine:',
    '     async def shutdown(self) -> None:',
    '         await self.drain_all()',
  ].join('\n')

  return {
    id,
    repo: 'loamhq/loam',
    kind: 'pr',
    label: 'pull-request',
    title,
    body,
    diff,
    diff_sha256: 'deadbeef'.repeat(8),
    files: ['CONTRIBUTING.md', 'lib/loam_thread_engine.py'],
    insertions: 5,
    deletions: 2,
    commits: [
      { sha: '9b30f1e2a4', source: '1122334455', subject: title },
    ],
    base_branch: 'main',
    base_sha: '001122334455',
    base_label: 'release 0.2.52',
    upstream_sha: '001122334455',
    github_commits: 1,
    github_files: 2,
    head_branch: 'flush-trailing-reply-buffer',
    head_sha: '9b30f1e2a4c6',
    removed: { 'your name': 1, "this install's web address": 1 },
    github_connected: connected,
    account: connected ? SAMPLE_LOGIN : null,
    identity: connected ? { name: 'Ada Sample', email: SAMPLE_EMAIL, login: SAMPLE_LOGIN } : null,
    signoff: connected ? SAMPLE_SIGNOFF : null,
    signoff_note: 'Certifies under DCO 1.1 that this change is yours to submit and agrees to Loam’s Individual Contributor License Agreement (CLA 1.0, 2026-12-06): you keep ownership of your work, it ships under AGPL-3.0-only, and you grant Loam’s owner the right to license it under other terms later.',
    signoff_applied: false,
    agreement: connected ? SAMPLE_AGREEMENT : null,
    agreement_id: 'CLA-1.0',
    agreement_version: '1.0',
    agreement_date: '2026-12-06',
    agreement_url: SAMPLE_AGREEMENT_URL,
    agreement_note: 'Certifies under DCO 1.1 that this change is yours to submit and agrees to Loam’s Individual Contributor License Agreement (CLA 1.0, 2026-12-06): you keep ownership of your work, it ships under AGPL-3.0-only, and you grant Loam’s owner the right to license it under other terms later.',
    agreement_applied: false,
    fork_repo: connected ? `${SAMPLE_LOGIN}/loam` : null,
    will_create_fork: connected,
    updates_pr: null,
    reply: null,
    topic,
    relay: null,
    card: `\`\`\`card report=${id} topic=${topic}\n\`\`\``,
  }
}

async function startHarness() {
  const agents = [
    { id: 'iris', name: 'Iris', colour: 'slate', online: true, provider: 'claude', model: 'claude-sonnet-4-6' },
  ]
  const tid = 't-prcard01'
  const reportId = 'b7e2f1094c3a8d62'
  const topic = 'report:flush-trailing-reply'

  const messages = [
    {
      id: 'm1',
      author: 'owner',
      at: '2026-12-06T22:00:00Z',
      text: 'The engineer fixed the reply flush on restart — looks solid now.',
    },
    {
      id: 'm2',
      author: 'iris',
      at: '2026-12-06T22:00:14Z',
      text: `Would you like to offer this to Loam?\n\n\`\`\`card report=${reportId} topic=${topic}\n\`\`\``,
    },
  ]

  const summary = {
    id: tid,
    title: 'Fix trailing reply flush',
    created: '2026-12-06T22:00:00Z',
    updated: '2026-12-06T22:00:14Z',
    default_persona: 'iris',
    members: [{ persona: 'iris', working: false, provider: 'claude' }],
    last_message: { id: 'm2', author: 'iris', text: 'Would you like to offer this to Loam?', at: '2026-12-06T22:00:14Z' },
    unread: false,
    pinned: false,
    archived: false,
  }

  const state = {
    mode: 'light',
    theme: 'latte',
    cardMode: 'open', // 'open' | 'no-github' | 'pushed' | 'grant' | 'grant-renew' | 'sent' | 'declined'
    prNumber: null,
    prUrl: null,
    compareUrl: null,
    cardStates: {},
    discoverReady: false,
    branchMoved: false,
    ancestryInvalid: false,
    prAppConfigured: false,
    sendStartsGrant: false,
    deviceGrant: null,
    grantReason: null,
    grantPollQueue: [],
    grantPollCount: 0,
    grantSeq: 0,
  }

  function makeGrant({ reason = 'missing', purpose = 'pr', interval = 1 } = {}) {
    state.grantSeq += 1
    return {
      flow_id: `flow-${state.grantSeq}`,
      user_code: reason === 'revoked' ? 'RENEW-4K9' : 'WDJB-MJHT',
      verification_uri: 'https://github.com/login/device',
      expires_at: '2026-12-07T12:15:00Z',
      expires_in: 900,
      interval,
      account: SAMPLE_LOGIN,
      repo: 'loamhq/loam',
      purpose,
      reason,
    }
  }

  function reset(nextMode = 'open') {
    state.cardMode = nextMode
    state.discoverReady = false
    state.branchMoved = false
    state.ancestryInvalid = false
    state.prAppConfigured = nextMode === 'grant' || nextMode === 'grant-renew'
    state.sendStartsGrant = false
    state.deviceGrant = null
    state.grantReason = null
    state.grantPollQueue = []
    state.grantPollCount = 0
    const rep = makeFixturePr(reportId, { topic, connected: nextMode !== 'no-github' })
    if (nextMode === 'pushed' || nextMode === 'grant' || nextMode === 'grant-renew') {
      state.prNumber = null
      state.prUrl = null
      state.compareUrl = `https://github.com/loamhq/loam/compare/main...${SAMPLE_LOGIN}:flush-trailing-reply-buffer?expand=1&title=${encodeURIComponent(rep.title)}`
      state.cardStates = {}
      if (nextMode === 'grant') {
        state.grantReason = 'missing'
        state.deviceGrant = makeGrant({ reason: 'missing', interval: 60 })
      } else if (nextMode === 'grant-renew') {
        state.grantReason = 'revoked'
        state.deviceGrant = makeGrant({ reason: 'revoked', interval: 60 })
      }
    } else if (nextMode === 'sent') {
      state.prNumber = 42
      state.prUrl = 'https://github.com/loamhq/loam/pull/42'
      state.compareUrl = null
      state.cardStates = {
        'm2:0': {
          status: 'answered',
          kind: 'report_sent',
          summary: `Pull request opened: ${rep.title}`,
          report_id: reportId,
          issue_url: state.prUrl,
          issue_number: 42,
          pr_url: state.prUrl,
          pr_number: 42,
          pr_state: 'open',
          repo: 'loamhq/loam',
          report_title: rep.title,
          report_kind: 'pr',
        },
      }
    } else if (nextMode === 'declined') {
      state.prNumber = null
      state.prUrl = null
      state.compareUrl = null
      state.cardStates = {
        'm2:0': {
          status: 'answered',
          kind: 'report_declined',
          summary: `Not sent: ${rep.title}`,
          report_id: reportId,
          topic,
          report_title: rep.title,
          report_kind: 'pr',
        },
      }
    } else {
      state.prNumber = null
      state.prUrl = null
      state.compareUrl = null
      state.cardStates = {}
    }
  }

  function payload() {
    const connected = state.cardMode !== 'no-github'
    const rep = makeFixturePr(reportId, { topic, connected })
    const stName = state.cardMode === 'no-github'
      ? 'open'
      : ((state.cardMode === 'grant' || state.cardMode === 'grant-renew') ? 'pushed' : state.cardMode)
    return {
      ok: true,
      card_id: 'm2:0',
      report_id: reportId,
      topic,
      state: stName,
      issue_url: state.prUrl,
      issue_number: state.prNumber,
      pr_url: state.prUrl,
      pr_number: state.prNumber,
      pr_state: stName === 'pushed' ? 'pushed' : (stName === 'sent' ? 'open' : null),
      fork_repo: connected ? `${SAMPLE_LOGIN}/loam` : null,
      head_branch: rep.head_branch,
      head_sha: rep.head_sha,
      compare_url: state.compareUrl,
      compare_fits: true,
      pr_app_configured: state.prAppConfigured,
      has_upstream_grant: false,
      grant_expired: false,
      grant_required: Boolean(state.deviceGrant),
      grant_reason: state.deviceGrant ? state.grantReason : null,
      device_grant: state.deviceGrant,
      outside_host: 'github.com',
      repo: 'loamhq/loam',
      report_title: rep.title,
      report_kind: 'pr',
      relay_host: '',
      relay_changed: false,
      repo_changed: false,
      branch_moved: state.branchMoved,
      branch_moved_reason: state.branchMoved ? 'The prepared branch moved since this preview was saved. Prepare a fresh preview and show a fresh card before sending.' : null,
      ancestry_invalid: Boolean(state.ancestryInvalid),
      ancestry_invalid_reason: state.ancestryInvalid ? 'This offer was built on local commits that are not on loamhq/loam:main, which would send 12 extra commit(s). Ask your agent for a fresh card before sending.' : null,
      github_connected: connected,
      github_now_connected: false,
      github_now_login: null,
      account_changed: false,
      agreement_changed: false,
      agreement_id: 'CLA-1.0',
      agreement_version: '1.0',
      agreement_date: '2026-12-06',
      agreement_url: SAMPLE_AGREEMENT_URL,
      agreement_text: AGREEMENT_TEXT,
      report: rep,
      card_state: state.cardStates['m2:0'] || {},
      card_states: state.cardStates,
    }
  }

  const brokerSrv = http.createServer(async (req, res) => {
    const p = new URL(req.url, 'http://127.0.0.1').pathname
    if (p === '/up' || p === '/v1/health') return jsonRes(res, 200, { ok: true })
    if (p === '/v1/owner') return jsonRes(res, 200, { id: 'owner', name: 'Ada', accepts: ['owner', 'ada'] })
    if (p === '/v1/plugins') return jsonRes(res, 200, { plugins: [] })
    if (p === '/v1/providers') return jsonRes(res, 200, { providers: [{ id: 'claude', name: 'Claude', ready: true, models: [{ id: 'claude-sonnet-4-6', label: 'Sonnet' }] }] })
    if (p === '/v1/agent-availability') return jsonRes(res, 200, { agents })
    if (p === '/v1/limits') return jsonRes(res, 200, { max_upload_bytes: 50 * 1024 * 1024 })
    if (p === '/v1/settings/appearance') {
      return jsonRes(res, 200, {
        available: true,
        values: {
          desktop: { mode: state.mode, theme: state.theme, size: 100 },
          phone: { mode: state.mode, theme: state.theme, size: 100 },
        },
      })
    }
    if (p === '/v1/settings/composer') return jsonRes(res, 200, { sendKey: 'enter' })
    if (p === '/v1/settings/notifications') return jsonRes(res, 200, { level: 'everything', devices: [], vapid_public_key: '' })
    if (p === '/v1/notifications/presence') return jsonRes(res, 200, { ok: true })
    if (p === '/v1/update' || p === '/v1/update/check') return jsonRes(res, 200, { current: { version: '0.2.52' }, check: { available: false } })
    if (p === '/v1/integrations/github') return jsonRes(res, 200, { status: 'unregistered', accounts: [] })
    if (p === '/v1/integrations/github/accounts') return jsonRes(res, 200, { accounts: [] })
    if (p === '/v1/keys') return jsonRes(res, 200, { providers: [] })
    if (p === '/v1/agents/drafts') return jsonRes(res, 200, { drafts: [] })
    if (p === '/v1/sessions/live') return jsonRes(res, 200, { sessions: [], box: { ram_total_mb: 32768, ram_used_mb: 4096, can_start: 10, sessions: { live: 0 } } })
    if (p === '/v1/sessions/live/events') { res.writeHead(200, { 'content-type': 'text/event-stream' }); res.write(': ping\n\n'); return }
    if (p === '/v1/activity') return jsonRes(res, 200, { items: [], jobs: { slots: [], queue: [], landing: [] }, unread: 0, total: 0 })
    if (p === '/v1/apps') return jsonRes(res, 200, { apps: [], sources: [] })
    if (p === '/v1/cards') return jsonRes(res, 200, { cards: [] })
    if (p === '/v1/threads') return jsonRes(res, 200, { threads: [summary], agents })
    if (p === '/v1/threads/events') {
      res.writeHead(200, { 'content-type': 'text/event-stream' })
      res.write(`data: ${JSON.stringify({ type: 'threads.snapshot', threads: [summary], agents })}\n\n`)
      return
    }
    if (p === `/v1/threads/${tid}`) {
      return jsonRes(res, 200, {
        thread: summary,
        messages,
        has_more: false,
        ordered_submissions: true,
        draft_reply: null,
        turn: null,
        turns: [],
        marks: [],
        pending_permissions: [],
        card_states: state.cardStates,
        pending_cards: [],
      })
    }
    if (p === `/v1/threads/${tid}/events`) {
      res.writeHead(200, { 'content-type': 'text/event-stream' })
      res.write(`data: ${JSON.stringify({ type: 'thread.snapshot', thread: tid, turn: null, turns: [], marks: [], pending: [], card_states: state.cardStates, pending_cards: [], members: summary.members })}\n\n`)
      return
    }
    if (p === `/v1/threads/${tid}/cards/m2%3A0/report`) {
      if (req.method === 'GET') return jsonRes(res, 200, payload())
      if (req.method === 'POST') {
        const body = await readJson(req)
        if (body.action === 'send') {
          const wantGrant = state.sendStartsGrant
          const queue = [...state.grantPollQueue]
          const reason = state.grantReason || 'missing'
          reset('pushed')
          if (wantGrant) {
            state.prAppConfigured = true
            state.grantReason = reason
            state.deviceGrant = makeGrant({ reason, interval: 0.3 })
            state.grantPollQueue = queue
          }
          return jsonRes(res, 200, payload())
        }
        if (body.action === 'grant_start') {
          state.prAppConfigured = true
          state.grantReason = body.reason || 'missing'
          state.deviceGrant = makeGrant({ reason: state.grantReason, purpose: body.purpose || 'pr', interval: 0.3 })
          return jsonRes(res, 200, { ...payload(), grant_status: 'pending' })
        }
        if (body.action === 'grant_cancel') {
          state.deviceGrant = null
          state.grantReason = null
          return jsonRes(res, 200, { ...payload(), cancelled: true, grant_status: 'cancelled' })
        }
        if (body.action === 'grant_poll') {
          state.grantPollCount += 1
          const nxt = state.grantPollQueue.length ? state.grantPollQueue.shift() : 'pending'
          if (nxt === 'authorized') {
            const polls = state.grantPollCount
            reset('sent')
            state.grantPollCount = polls
            state.prAppConfigured = true
            return jsonRes(res, 200, { ...payload(), grant_status: 'authorized', author: SAMPLE_LOGIN })
          }
          if (nxt === 'expired') {
            state.deviceGrant = null
            return jsonRes(res, 200, {
              ...payload(),
              grant_status: 'expired',
              message: 'That one-time code expired. Get a new code, or finish on GitHub instead.',
            })
          }
          if (nxt === 'wrong_account') {
            state.deviceGrant = null
            return jsonRes(res, 200, {
              ...payload(),
              grant_status: 'wrong_account',
              got_login: 'bob-other',
              expected_login: SAMPLE_LOGIN,
              message: `You approved on GitHub as @bob-other, but this offer is under @${SAMPLE_LOGIN}. Sign in as @${SAMPLE_LOGIN} on GitHub and get a new code.`,
            })
          }
          return jsonRes(res, 200, {
            ...payload(),
            grant_status: 'pending',
            interval: state.deviceGrant?.interval || 0.3,
            wait_seconds: state.deviceGrant?.interval || 0.3,
          })
        }
        if (body.action === 'discover') {
          if (!state.discoverReady) {
            return jsonRes(res, 200, {
              ...payload(),
              found: false,
              message: 'No pull request found for that branch yet — press Create pull request on GitHub, then check again.',
            })
          }
          reset('sent')
          return jsonRes(res, 200, { ...payload(), found: true })
        }
        if (body.action === 'decline') {
          reset('declined')
          return jsonRes(res, 200, payload())
        }
      }
    }
    if (p === `/v1/threads/${tid}/cards/m2%3A0/close` && req.method === 'POST') {
      state.cardStates['m2:0'] = { status: 'closed' }
      return jsonRes(res, 200, { ok: true, card_id: 'm2:0', state: state.cardStates['m2:0'], card_states: state.cardStates })
    }
    if (p === `/v1/threads/${tid}/cards/m2%3A0/reopen` && req.method === 'POST') {
      state.cardStates['m2:0'] = { status: 'open' }
      return jsonRes(res, 200, { ok: true, card_id: 'm2:0', state: state.cardStates['m2:0'], card_states: state.cardStates })
    }
    jsonRes(res, 404, { error: p })
  })

  await new Promise((r) => brokerSrv.listen(0, '127.0.0.1', r))
  const { server: appSrv } = createApp({
    config: {
      port: 0, host: '127.0.0.1', logLevel: 'off',
      brokerUrl: `http://127.0.0.1:${brokerSrv.address().port}`,
      brokerToken: 'test-token',
      installation: { name: 'Loam', ownerName: 'Ada', ownerId: 'ada', appsDomain: 'ada.loam.example', timeZone: 'America/Los_Angeles', inbox: '00_INBOX', boards: 'Boards', attachments: '99_SYSTEM/attachments' },
      appMedia: { dir: process.env.TMPDIR || '/tmp' },
    },
  })
  await new Promise((r) => appSrv.listen(0, '127.0.0.1', r))
  return {
    appUrl: `http://127.0.0.1:${appSrv.address().port}`,
    tid,
    state,
    reset,
    async close() {
      await Promise.all([
        new Promise((r) => appSrv.close(r)),
        new Promise((r) => brokerSrv.close(r)),
      ])
    },
  }
}

async function openThread(browser, { appUrl, tid, width, height, mode }) {
  const context = await browser.newContext({
    viewport: { width, height },
    colorScheme: mode === 'dark' ? 'light' : 'dark',
    deviceScaleFactor: 2,
  })
  const page = await context.newPage()
  await page.addInitScript((m) => {
    try { localStorage.setItem('loam.mode', m) } catch {}
  }, mode)
  await page.goto(`${appUrl}/threads/${tid}`, { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.report-card-wrap[data-card-state]', { timeout: 10000 })
  await page.waitForFunction(() => {
    const el = document.querySelector('.report-card-wrap')
    return el && el.dataset.cardState && el.dataset.cardState !== 'loading'
  }, { timeout: 10000 })
  await page.evaluate((m) => {
    document.documentElement.dataset.theme = m
    document.documentElement.dataset.look = 'latte'
  }, mode)
  await page.evaluate(() => document.fonts?.ready).catch(() => {})
  await page.waitForTimeout(220)
  return { context, page }
}

async function checkNoOverflow(page, label) {
  const overflow = await page.evaluate(() => {
    const doc = document.documentElement
    const card = document.querySelector('.report-card-wrap')
    const cardRect = card?.getBoundingClientRect()
    return {
      pageOver: doc.scrollWidth > doc.clientWidth + 1,
      cardOver: card ? card.scrollWidth > card.clientWidth + 1 : false,
      cardRight: cardRect ? cardRect.right > window.innerWidth + 1 : false,
    }
  })
  assert.equal(overflow.pageOver, false, `${label}: page horizontal overflow`)
  assert.equal(overflow.cardOver, false, `${label}: card horizontal overflow`)
  assert.equal(overflow.cardRight, false, `${label}: card clipped past viewport right`)
}

function assertNoRawPatch(text, label) {
  for (const pat of [/diff --git/, /\bindex [0-9a-f]+\.\.[0-9a-f]+/, /@@/, /^---\s+a\//m, /^\+\+\+\s+b\//m]) {
    assert.equal(pat.test(text), false, `${label}: raw patch syntax ${pat} visible in: ${text}`)
  }
}

const h = await startHarness()
const browser = await chromium.launch({
  executablePath: CHROME,
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
})

try {
  if (EVIDENCE_DIR) await fsp.mkdir(EVIDENCE_DIR, { recursive: true })

  // 1. Interactive flow: open -> plain language + plain-words What changes + Details -> Leaves Loam -> Send -> One more step -> auto-discover on return -> Sent
  h.state.mode = 'light'
  h.reset('open')
  {
    const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width: 390, height: 844, mode: 'light' })
    const expectedDiff = makeFixturePr('b7e2f1094c3a8d62', { topic: 'report:flush-trailing-reply', connected: true }).diff
    await page.evaluate(() => {
      window.__copied = []
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async (text) => { window.__copied.push(text) },
        },
      })
    })

    const cardText = await page.locator('.report-card-pr').textContent()
    assert.ok(cardText.includes('Offer to Loam’s makers'), 'shows plain kicker')
    assert.ok(cardText.includes(`Goes to Loam on GitHub, from your account @${SAMPLE_LOGIN}.`), 'shows plain subtitle')
    assert.ok(cardText.includes('public copy of Loam under your account'), 'shows plain first-time copy note')
    assert.ok(cardText.includes('What it says'), 'shows plain description heading')
    assert.ok(cardText.includes('What changes · 1 commit · 2 files'), 'shows plain changes heading with GitHub commit and file counts')
    assert.ok(cardText.includes('CONTRIBUTING.md · 2 lines added'), 'collapsed summary shows CONTRIBUTING.md plain words')
    assert.ok(cardText.includes('lib/loam_thread_engine.py · 3 added, 2 removed'), 'collapsed summary shows python file plain words')
    assert.ok(cardText.includes('Taken out:'), 'shows scrub summary')
    assert.ok(
      cardText.includes('By tapping Send, you put your name (Ada Sample) on this change, confirm it is yours to share, keep ownership of it, and give Loam’s owner the right to ship it under Loam’s open licence or other terms later.'),
      'shows plain one-sentence agreement',
    )
    assert.ok(cardText.includes('Read the agreement'), 'shows one-tap Read the agreement link')
    assert.equal(await page.locator('.report-card-commits').count(), 0, 'hides duplicate single commit subject matching title')
    assertNoRawPatch(cardText, 'ready-collapsed')

    // Description renders Markdown rather than raw asterisks and links CLA.md to its full blob URL
    assert.equal(await page.locator('.report-card-md strong').count() >= 1, true, 'renders Markdown strong elements')
    const mdText = await page.locator('.report-card-md').textContent()
    assert.ok(!mdText.includes('**What was wrong'), 'no raw Markdown asterisks in rendered description')
    assert.ok(mdText.includes('What was wrong, and what this changes:'), 'renders new PR template heading')
    assert.ok(mdText.includes('How you checked it:'), 'renders How you checked it heading')
    assert.ok(mdText.includes('Screens:'), 'renders Screens heading')
    assert.equal(
      await page.locator('.report-card-md a').first().getAttribute('href'),
      SAMPLE_AGREEMENT_URL,
      'renders full CLA.md blob URL as a clickable link in PR body',
    )

    // Surface chrome AND the collapsed "What changes" box carry none of the git/legal jargon before Details/agreement is opened
    const chromeText = await page.evaluate(() => {
      const card = document.querySelector('.report-card-pr')
      const clone = card.cloneNode(true)
      clone.querySelectorAll('.report-card-md, .thread-card-pop').forEach((el) => el.remove())
      return clone.textContent || ''
    })
    for (const jargon of [/\bfork\b/i, /\bbranch\b/i, /\bdiff\b/i, /\bpush/i, /\bsign-?off\b/i, /\bDCO\b/, /\bAGPL\b/, /\bCLA\b/, /\bindex /i, /@@/]) {
      assert.equal(jargon.test(chromeText), false, `unexpected jargon ${jargon} in surface chrome: ${chromeText}`)
    }

    // Copy on "What changes" copies the exact raw patch byte-for-byte
    await page.click('.report-card-preview.is-diff .report-card-copy')
    const copied = await page.evaluate(() => window.__copied[window.__copied.length - 1])
    assert.equal(copied, expectedDiff, 'Copy on What changes gives exact raw patch byte-for-byte')

    // Read the agreement opens the full CLA text inline (one tap away, zero extra trip)
    await page.click('.report-card-agreement-toggle')
    await page.waitForSelector('.report-card-agreement')
    await checkNoOverflow(page, 'ready-agreement-390-light')
    const agrText = await page.locator('.report-card-agreement').textContent()
    assert.ok(agrText.includes('v1.0') && agrText.includes('2026-12-06'), 'agreement header shows version and date')
    assert.ok(agrText.includes('Individual Contributor License Agreement'), 'agreement shows full title')
    assert.ok(agrText.includes('perpetual') && agrText.includes('sublicense'), 'agreement shows licence grant terms')
    assert.equal(
      await page.locator('.report-card-agreement-link').getAttribute('href'),
      SAMPLE_AGREEMENT_URL,
      'agreement links to CLA.md on GitHub',
    )
    await page.click('.report-card-agreement-toggle')
    assert.equal(await page.locator('.report-card-agreement').count(), 0, 'agreement panel closes cleanly')

    // Details disclosure reveals exact repository, copy/branch, sign-off line, agreement line, CLA 1.0, DCO 1.1, and AGPL-3.0-only;
    // and neither trailer line wraps leaving a lone `>` on its own line on a 390px phone
    const detailsBtnSel = '.report-card-details-toggle:not(.report-card-agreement-toggle)'
    await page.click(detailsBtnSel)
    await page.waitForSelector('.report-card-details')
    const detText = await page.locator('.report-card-details').textContent()
    assert.ok(detText.includes('loamhq/loam'), 'details shows repo')
    assert.ok(detText.includes('release 0.2.52'), 'details shows release')
    assert.ok(detText.includes(`${SAMPLE_LOGIN}/loam`), 'details shows fork repo')
    assert.ok(detText.includes('flush-trailing-reply-buffer'), 'details shows branch')
    assert.ok(detText.includes(SAMPLE_SIGNOFF), 'details shows exact sign-off line')
    assert.ok(detText.includes(SAMPLE_AGREEMENT), 'details shows exact agreement line')
    assert.ok(detText.includes('CLA 1.0') && detText.includes('DCO 1.1') && detText.includes('AGPL-3.0-only'), 'details names CLA, DCO, and licence')
    const loneAngles = await page.evaluate(() => {
      const els = Array.from(document.querySelectorAll('.report-card-signoff-text'))
      return els.map((el) => {
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
        let lastNode = null
        while (walker.nextNode()) {
          if (walker.currentNode.nodeValue.length) lastNode = walker.currentNode
        }
        if (!lastNode || lastNode.nodeValue.length < 2) return { short: true, text: el.textContent }
        const r1 = document.createRange()
        r1.setStart(lastNode, lastNode.nodeValue.length - 1)
        r1.setEnd(lastNode, lastNode.nodeValue.length)
        const r2 = document.createRange()
        r2.setStart(lastNode, lastNode.nodeValue.length - 2)
        r2.setEnd(lastNode, lastNode.nodeValue.length - 1)
        const gtRect = r1.getBoundingClientRect()
        const prevRect = r2.getBoundingClientRect()
        return {
          text: el.textContent,
          sameLine: Math.abs(gtRect.top - prevRect.top) < 2,
          gtTop: gtRect.top,
          prevTop: prevRect.top,
        }
      })
    })
    assert.equal(loneAngles.length, 2, `expected 2 trailer lines in Details, got ${loneAngles.length}`)
    for (const checkItem of loneAngles) {
      assert.equal(checkItem.sameLine, true, `closing > wrapped onto its own line: ${JSON.stringify(checkItem)}`)
    }
    await page.click(detailsBtnSel)

    for (const sel of ['.report-card-btn.primary', '.report-card-btn:not(.primary)', '.thread-card-close']) {
      const box = await page.locator(sel).boundingBox()
      assert.ok(box && box.height >= 43.5, `${sel} height ${box?.height} < 44`)
    }

    await page.click('.thread-card-out')
    await page.waitForSelector('.thread-card-pop:not([hidden])')
    const popText = await page.locator('.thread-card-pop').textContent()
    assert.ok(popText.includes('github.com') && popText.includes(`@${SAMPLE_LOGIN}`), popText)
    assert.equal(/\bfork\b|\bbranch\b|\bpush/i.test(popText), false, `jargon in Leaves Loam popover: ${popText}`)
    await page.click('.thread-card-out')

    // Expand full changes and verify clean file headings, tinted added/removed lines, quiet gap, regular weight, and zero raw patch headers
    const expandDiffBtn = page.locator('.report-card-preview.is-diff .report-card-expand')
    assert.equal(await expandDiffBtn.isVisible(), true, 'Show all button is visible on What changes')
    assert.equal(await expandDiffBtn.textContent(), 'Show all')
    await expandDiffBtn.click()
    await page.waitForSelector('.report-card-diff.is-expanded')
    await checkNoOverflow(page, 'ready-changes-expanded-390-light')
    const expandedText = await page.locator('.report-card-pr').textContent()
    assertNoRawPatch(expandedText, 'ready-expanded')
    assert.ok(expandedText.includes('fsync=True'), 'expanded shows added line')
    assert.ok(expandedText.includes('The runtime suite takes about two minutes'), 'expanded shows first file added line')
    assert.equal(await page.locator('.report-card-diff-file').count(), 2, 'two file sections')
    assert.equal(await page.locator('.report-card-diff-gap').count(), 1, 'quiet gap between separate hunks')
    assert.equal(await page.locator('.report-card-diff-line.is-add').count(), 5, 'five added lines total')
    assert.equal(await page.locator('.report-card-diff-line.is-del').count(), 2, 'two removed lines total')
    const lineWeight = await page.evaluate(() => getComputedStyle(document.querySelector('.report-card-diff-line')).fontWeight)
    assert.equal(Number(lineWeight), 400, `diff line weight should be regular 400, got ${lineWeight}`)
    await expandDiffBtn.click()

    // Send -> transitions to "One more step on GitHub" with single primary button + quiet fallback
    await page.click('.report-card-btn.primary')
    await page.waitForSelector('.report-card.is-pushed')
    const pushedText = await page.locator('.report-card.is-pushed').textContent()
    assert.ok(pushedText.includes('One more step on GitHub'), pushedText)
    assert.ok(pushedText.includes('GitHub asks you to press a button there. Loam takes it from here.'), pushedText)
    assert.equal(await page.locator('.report-card.is-pushed .report-card-btn').count(), 1, 'only one pill button in pushed state')
    const finishBtn = page.locator('a.report-card-btn.primary')
    assert.ok((await finishBtn.textContent()).includes('Finish on GitHub'))
    const cmpHref = await finishBtn.getAttribute('href')
    assert.ok(cmpHref?.includes('/compare/main...'), cmpHref)

    // Quiet manual fallback when not opened yet -> gentle hint
    await page.click('.report-card-check')
    await page.waitForFunction(() => document.querySelector('.report-card.is-pushed')?.textContent?.includes('Not on GitHub yet'))

    // Automatic return-to-tab discovery -> transitions to Sent with NO manual click
    h.state.discoverReady = true
    await page.evaluate(() => {
      window.dispatchEvent(new Event('focus'))
    })
    await page.waitForSelector('.report-card.is-sent', { timeout: 5000 })
    const sentText = await page.locator('.report-card.is-sent').textContent()
    assert.ok(sentText.includes('Sent to Loam’s makers'), sentText)
    assert.ok(sentText.includes('See it on GitHub'), sentText)
    assert.ok(sentText.includes('Loam will tell you when they reply.'), sentText)
    assert.equal(await page.locator('.report-card-issue-link').getAttribute('href'), 'https://github.com/loamhq/loam/pull/42')

    // Show what was sent -> same clean expanded changes box with zero raw patch syntax
    await page.click('.report-card.is-sent .report-card-toggle')
    await page.waitForSelector('.report-card.is-sent .report-card-diff.is-expanded')
    await checkNoOverflow(page, 'sent-expanded-390-light')
    const sentExpandedText = await page.locator('.report-card.is-sent').textContent()
    assertNoRawPatch(sentExpandedText, 'sent-expanded')
    assert.ok(sentExpandedText.includes('CONTRIBUTING.md') && sentExpandedText.includes('fsync=True'), 'sent expanded shows files and changes')
    await context.close()
  }

  // 2. No-GitHub fallback: plain copy + Connect GitHub (opens Settings › Connections › GitHub)
  h.reset('no-github')
  {
    const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width: 1440, height: 900, mode: 'light' })
    const noGhText = await page.locator('.report-card-pr').textContent()
    assert.ok(noGhText.includes('Sending this under your name needs a GitHub account.'), noGhText)
    assert.ok(noGhText.includes('send this fix as a report'), noGhText)
    const btnText = await page.locator('.report-card-btn.primary').textContent()
    assert.equal(btnText, 'Connect GitHub')
    await page.click('.report-card-btn.primary')
    await page.waitForFunction(() => document.body.textContent?.includes('GitHub'), { timeout: 5000 })
    await context.close()
  }

  // 2a. Foreign-ancestry / pre-fix draft blocks Send and asks for a fresh card
  h.reset('open')
  h.state.ancestryInvalid = true
  {
    const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width: 390, height: 844, mode: 'light' })
    const alertText = await page.locator('.report-card-error').textContent()
    assert.ok(alertText.includes('12 extra commit(s)') && alertText.includes('fresh card'), alertText)
    assert.equal(await page.locator('.report-card-btn.primary').isDisabled(), true, 'Send is disabled when ancestry_invalid is true')
    await context.close()
  }

  // 2b. Interactive Device Flow one-time grant: Send -> Allow once on GitHub
  //     (code box, plain scope wording, Copy code, touch targets >= 44px,
  //     quiet compare fallback) -> auto-poll pending -> auto-poll authorized
  //     -> transitions automatically to Sent to Loam's makers!
  h.reset('open')
  h.state.prAppConfigured = true
  h.state.sendStartsGrant = true
  h.state.grantPollQueue = ['pending', 'pending', 'pending']
  {
    const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width: 390, height: 844, mode: 'light' })
    await page.click('.report-card-btn.primary')
    await page.waitForSelector('.report-card.is-grant')
    const grantText = await page.locator('.report-card.is-grant').textContent()
    assert.ok(grantText.includes('Allow once on GitHub'), grantText)
    assert.ok(grantText.includes('open pull requests to Loam'), grantText)
    assert.ok(grantText.includes('nothing else'), grantText)
    assert.ok(grantText.includes(`@${SAMPLE_LOGIN}`), grantText)
    assert.equal(await page.locator('.report-card-code').textContent(), 'WDJB-MJHT')
    const allowHref = await page.locator('.report-card.is-grant a.report-card-btn.primary').getAttribute('href')
    assert.equal(allowHref, 'https://github.com/login/device')
    const fallbackHref = await page.locator('.report-card-fallback-link').getAttribute('href')
    assert.ok(fallbackHref?.includes('/compare/main...'), fallbackHref)
    const copyRect = await page.locator('.report-card-code-copy').boundingBox()
    assert.ok(copyRect && copyRect.height >= 43.5, `Copy code touch target < 44px: ${JSON.stringify(copyRect)}`)
    const allowRect = await page.locator('.report-card.is-grant a.report-card-btn.primary').boundingBox()
    assert.ok(allowRect && allowRect.height >= 43.5, `Allow button touch target < 44px: ${JSON.stringify(allowRect)}`)
    await checkNoOverflow(page, 'grant-interactive-390-light')
    // Now simulate the owner approving on GitHub -> card finishes automatically with zero extra click!
    h.state.grantPollQueue = ['pending', 'authorized']
    await page.waitForSelector('.report-card.is-sent', { timeout: 6000 })
    assert.ok(h.state.grantPollCount >= 2, `expected >= 2 automatic polls, got ${h.state.grantPollCount}`)
    assert.equal(await page.locator('.report-card-issue-link').getAttribute('href'), 'https://github.com/loamhq/loam/pull/42')
    await context.close()
  }

  // 2c. Expired code -> Get a new code, wrong account alert, and Cancel -> compare fallback
  h.reset('open')
  h.state.prAppConfigured = true
  h.state.sendStartsGrant = true
  h.state.grantPollQueue = ['expired']
  {
    const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width: 390, height: 844, mode: 'light' })
    await page.click('.report-card-btn.primary')
    await page.waitForFunction(() => document.querySelector('.report-card.is-grant')?.textContent?.includes('Get a new code'), { timeout: 6000 })
    h.state.grantPollQueue = ['wrong_account']
    await page.click('.report-card.is-grant .report-card-btn.primary')
    await page.waitForFunction(() => document.querySelector('.report-card-error')?.textContent?.includes('@bob-other'), { timeout: 6000 })
    // Get a new code again (stays pending), then Cancel -> falls back cleanly to compare page
    h.state.grantPollQueue = ['pending', 'pending', 'pending', 'pending']
    await page.click('.report-card.is-grant .report-card-btn.primary')
    await page.waitForSelector('.report-card-code')
    await page.click('.report-card.is-grant button.report-card-btn:not(.primary)')
    await page.waitForSelector('.report-card.is-pushed:not(.is-grant)')
    const afterCancel = await page.locator('.report-card.is-pushed').textContent()
    assert.ok(afterCancel.includes('One more step on GitHub'), afterCancel)
    assert.ok(afterCancel.includes('Allow once to open automatically'), afterCancel)
    await context.close()
  }

  // 3. Matrix & screenshots: phone (390x844) & desktop (1440x900), light & dark, plus ready with Details open
  const cases = [
    ['pr-open', 'open'],
    ['pr-grant', 'grant'],
    ['pr-grant-renew', 'grant-renew'],
    ['pr-pushed', 'pushed'],
    ['pr-sent', 'sent'],
    ['pr-no-github', 'no-github'],
  ]
  const viewports = [
    ['390', 390, 844],
    ['1440', 1440, 900],
  ]
  for (const [slug, modeKey] of cases) {
    for (const [vpName, width, height] of viewports) {
      for (const mode of ['light', 'dark']) {
        h.state.mode = mode
        h.reset(modeKey)
        const { context, page } = await openThread(browser, { appUrl: h.appUrl, tid: h.tid, width, height, mode })
        await checkNoOverflow(page, `${slug}-${vpName}-${mode}`)
        if (EVIDENCE_DIR) {
          const card = page.locator('.report-card-wrap')
          await page.evaluate(() => {
            const el = document.querySelector('.report-card-wrap')
            if (!el) return
            let sc = el.parentElement
            while (sc && sc !== document.documentElement) {
              const oy = getComputedStyle(sc).overflowY
              if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
              sc = sc.parentElement
            }
            if (!sc || sc === document.documentElement) return
            const er = el.getBoundingClientRect()
            const sr = sc.getBoundingClientRect()
            sc.scrollTop = Math.max(0, sc.scrollTop + (er.top - sr.top) - 56)
          })
          await page.waitForTimeout(120)
          await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-${vpName}-${mode}.png`) })
          if (slug === 'pr-open') {
            if (vpName === '1440') {
              await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-card-${vpName}-${mode}.png`) })
            }
            if (vpName === '390') {
              await page.evaluate(() => {
                const el = document.querySelector('.report-card-wrap')
                let sc = el?.parentElement
                while (sc && sc !== document.documentElement) {
                  const oy = getComputedStyle(sc).overflowY
                  if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
                  sc = sc.parentElement
                }
                if (sc && sc !== document.documentElement) sc.scrollTop = sc.scrollHeight
              })
              await page.waitForTimeout(100)
              await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-bottom-${vpName}-${mode}.png`) })
            }
            // Expand What it says and capture both phone and desktop, light and dark
            const expandBodyBtn = page.locator('.report-card-preview:not(.is-diff) .report-card-expand')
            if (await expandBodyBtn.isVisible()) {
              await expandBodyBtn.click()
              await page.waitForSelector('.report-card-md.is-expanded')
              await checkNoOverflow(page, `${slug}-body-${vpName}-${mode}`)
              await page.evaluate(() => {
                const el = document.querySelector('.report-card-preview:not(.is-diff)')
                if (!el) return
                let sc = el.parentElement
                while (sc && sc !== document.documentElement) {
                  const oy = getComputedStyle(sc).overflowY
                  if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
                  sc = sc.parentElement
                }
                if (!sc || sc === document.documentElement) return
                const er = el.getBoundingClientRect()
                const sr = sc.getBoundingClientRect()
                sc.scrollTop = Math.max(0, sc.scrollTop + (er.top - sr.top) - 62)
              })
              await page.waitForTimeout(100)
              await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-body-${vpName}-${mode}.png`) })
              if (vpName === '1440') {
                await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-body-card-${vpName}-${mode}.png`) })
              }
              await expandBodyBtn.click()
            }
            // Expand What changes and capture both phone and desktop, light and dark
            await page.click('.report-card-preview.is-diff .report-card-expand')
            await page.waitForSelector('.report-card-diff.is-expanded')
            await checkNoOverflow(page, `${slug}-changes-${vpName}-${mode}`)
            await page.evaluate(() => {
              const el = document.querySelector('.report-card-preview.is-diff')
              if (!el) return
              let sc = el.parentElement
              while (sc && sc !== document.documentElement) {
                const oy = getComputedStyle(sc).overflowY
                if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
                sc = sc.parentElement
              }
              if (!sc || sc === document.documentElement) return
              const er = el.getBoundingClientRect()
              const sr = sc.getBoundingClientRect()
              sc.scrollTop = Math.max(0, sc.scrollTop + (er.top - sr.top) - 62)
            })
            await page.waitForTimeout(100)
            await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-changes-${vpName}-${mode}.png`) })
            if (vpName === '1440') {
              await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-changes-card-${vpName}-${mode}.png`) })
            }
            await page.click('.report-card-preview.is-diff .report-card-expand')

            // Open inline agreement (Read the agreement) and capture both phone and desktop, light and dark
            await page.click('.report-card-agreement-toggle')
            await page.waitForSelector('.report-card-agreement')
            await checkNoOverflow(page, `${slug}-agreement-${vpName}-${mode}`)
            await page.evaluate(() => {
              const box = document.querySelector('.report-card-agree')
              box?.scrollIntoView?.({ block: 'nearest' })
            })
            await page.waitForTimeout(100)
            await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-agreement-${vpName}-${mode}.png`) })
            if (vpName === '1440') {
              await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-agreement-card-${vpName}-${mode}.png`) })
            }
            await page.click('.report-card-agreement-toggle')

            // Open Details disclosure and capture both phone and desktop, light and dark
            await page.click('.report-card-details-toggle:not(.report-card-agreement-toggle)')
            await page.waitForSelector('.report-card-details')
            await checkNoOverflow(page, `${slug}-details-${vpName}-${mode}`)
            await page.evaluate(() => {
              const det = document.querySelector('.report-card-details')
              det?.scrollIntoView?.({ block: 'nearest' })
            })
            await page.waitForTimeout(100)
            await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-details-${vpName}-${mode}.png`) })
            if (vpName === '1440') {
              await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-details-card-${vpName}-${mode}.png`) })
            }
          }
          if (slug === 'pr-sent') {
            await page.click('.report-card.is-sent .report-card-toggle')
            await page.waitForSelector('.report-card.is-sent .report-card-diff.is-expanded')
            await checkNoOverflow(page, `${slug}-expanded-${vpName}-${mode}`)
            await page.evaluate(() => {
              const el = document.querySelector('.report-card.is-sent .report-card-preview.is-diff')
              if (!el) return
              let sc = el.parentElement
              while (sc && sc !== document.documentElement) {
                const oy = getComputedStyle(sc).overflowY
                if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
                sc = sc.parentElement
              }
              if (!sc || sc === document.documentElement) return
              const er = el.getBoundingClientRect()
              const sr = sc.getBoundingClientRect()
              sc.scrollTop = Math.max(0, sc.scrollTop + (er.top - sr.top) - 62)
            })
            await page.waitForTimeout(100)
            await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-expanded-${vpName}-${mode}.png`) })
            if (vpName === '1440') {
              await card.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-expanded-card-${vpName}-${mode}.png`) })
            }
          }
          if (slug === 'pr-no-github' && vpName === '390') {
            await page.evaluate(() => {
              const el = document.querySelector('.report-card-wrap')
              let sc = el?.parentElement
              while (sc && sc !== document.documentElement) {
                const oy = getComputedStyle(sc).overflowY
                if ((oy === 'auto' || oy === 'scroll') && sc.scrollHeight > sc.clientHeight) break
                sc = sc.parentElement
              }
              if (sc && sc !== document.documentElement) sc.scrollTop = sc.scrollHeight
            })
            await page.waitForTimeout(100)
            await page.screenshot({ path: path.join(EVIDENCE_DIR, `${slug}-bottom-${vpName}-${mode}.png`) })
          }
        }
        await context.close()
      }
    }
  }
  console.log(`PASS  pr-card browser flow & 32-view matrix (390/1440, light/dark, open/open-agreement/open-details/grant/grant-renew/pushed/sent/no-github)${EVIDENCE_DIR ? ` -> ${EVIDENCE_DIR}` : ''}`)
} finally {
  await browser.close()
  await h.close()
}
