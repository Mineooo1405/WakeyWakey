import './workspace-guard.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { EventEmitter } from 'node:events'

import { WakeyBridge } from '../wakey-bridge.js'
import { RemoteStreams } from '../remotes.js'
import {
  HEALTH_STALE_MS, evaluateHealthIssues, formatAge, ignoredDaemonKeys, reconcileHealthEpisodes,
} from '../health.js'
import { showWindowsToast, toastScript, toastXml } from '../notify.js'

const NOW = Date.parse('2027-01-15T08:00:00.000Z')

function tmpHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-health-'))
}

function writeState(home, state) {
  fs.writeFileSync(path.join(home, 'wakey-plugin-state.json'), JSON.stringify(state))
}

function readState(home) {
  return JSON.parse(fs.readFileSync(path.join(home, 'wakey-plugin-state.json'), 'utf8'))
}

function appendedEvent(home, event) {
  fs.appendFileSync(path.join(home, 'events.jsonl'), JSON.stringify(event) + '\n')
}

class FakeAgent {
  constructor() {
    this.status = 'idle'
    this.received = []
  }
  followup(message) { this.received.push(message) }
  steer(message) { this.received.push(message) }
}

async function waitFor(check, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (check()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error('timed out waiting for condition')
}

function success(session, job, seq) {
  return {
    id: `${job}:${seq}`, seq, ts: new Date().toISOString(), job, job_name: job, session,
    project: 'dense', type: 'monitor', rule: 'container_exited', label: 'completed',
    evidence: { exit_code: 0, status: 'exited' },
    digest: `[wakey] container_exited ${job} exit=0 (completed)`,
  }
}

test('health issues cover all three conditions and use the 10-minute boundary', () => {
  const state = {
    health: {
      daemons: { dense: { last_tick_at: NOW - HEALTH_STALE_MS - 1 } },
      streams: { lab: { connected: true, last_line_at: NOW - HEALTH_STALE_MS } },
    },
    liveSessions: [],
    pending: { 'pin-session': [{ id: 'held-for-pin' }] },
    workspacePending: [],
  }
  const pins = { dense: { session: 'pin-session' } }
  let issues = evaluateHealthIssues(state, { pins, now: NOW })
  assert.deepEqual(Object.keys(issues).sort(), ['daemon:dense', 'pending:dense'])
  assert.match(issues['daemon:dense'].body, /last tick 10m1s ago/)
  assert.match(issues['pending:dense'].body, /1 wake\(s\) for dense pending/)
  // Exactly 10 minutes is not "more than 10 min".
  state.health.streams.lab.last_line_at = NOW - HEALTH_STALE_MS - 1
  issues = evaluateHealthIssues(state, { pins, now: NOW })
  assert.ok(issues['stream:lab'])
  assert.match(issues['stream:lab'].body, /no data for 10m1s/)
  state.liveSessions = [{ id: 'pin-session' }]
  issues = evaluateHealthIssues(state, { pins, now: NOW })
  assert.equal(issues['pending:dense'], undefined)
  assert.equal(formatAge(HEALTH_STALE_MS), '10m')
  assert.equal(formatAge(61_000), '1m1s')
})

test('workspace-pending wakes count when the pinned session is offline', () => {
  const state = {
    health: {}, liveSessions: [], pending: {},
    workspacePending: [
      { id: 'a', project: 'dense' }, { id: 'b', project: 'other' },
    ],
  }
  const issues = evaluateHealthIssues(state, { pins: { dense: 'offline-pin' }, now: NOW })
  assert.equal(issues['pending:dense'].count, 1)
})

test('an undeliverable wake is an active health problem', () => {
  const state = {
    health: {}, liveSessions: [], pending: {}, workspacePending: [],
    undeliverable: [{
      id: 'job:41', project: 'ghost', target: '', rule: 'progress_check',
      reason: "event has no session or target and project 'ghost' has no registration",
    }],
  }
  const issues = evaluateHealthIssues(state, { pins: {}, now: NOW })
  const issue = issues['undeliverable:job:41']
  assert.ok(issue)
  assert.equal(issue.kind, 'undeliverable')
  assert.equal(issue.project, 'ghost')
  assert.match(issue.body, /wake job:41 for ghost cannot be delivered/)
  assert.match(issue.body, /project 'ghost' has no registration/)
  assert.match(issue.fingerprint, /undeliverable\|job:41\|/)
})

test('a session_replaced courtesy notice is never a health problem or toast', () => {
  const notice = {
    id: 'session:35', seq: 35, project: 'mock', job: 'session',
    rule: 'session_replaced', label: 'session_replaced',
    session: 'session-old', target: 'session:session-old',
  }
  const pins = { mock: { session: 'session-old' } }
  const state = {
    health: {}, liveSessions: [], held: { mock: [notice] },
    pending: { 'session-old': [notice] },
    workspacePending: [notice],
    undeliverable: [{ ...notice, reason: 'must not be reported' }],
  }
  assert.deepEqual(evaluateHealthIssues(state, { pins, now: NOW }), {})
  assert.deepEqual(reconcileHealthEpisodes(state, {}, NOW), [])

  // A real job wake in the same queue keeps the strict pending/undeliverable rules.
  const job = {
    id: 'session:36', seq: 36, project: 'mock', job: 'trace_job',
    rule: 'progress_check', label: 'progress_check',
  }
  state.pending['session-old'] = [job]
  state.undeliverable = [{ ...job, reason: 'no route' }]
  const issues = evaluateHealthIssues(state, { pins, now: NOW })
  assert.equal(issues['pending:mock'].count, 1)
  assert.equal(issues['undeliverable:session:36'].kind, 'undeliverable')
})

test('a planned stop without a route is ignored; a route or a crash still reports a problem', () => {
  const stale = NOW - HEALTH_STALE_MS - 1
  const state = {
    health: {
      daemons: {
        dense: { pid_alive: false, status: 'stopped', last_tick_at: stale },
      },
    },
  }
  assert.equal(evaluateHealthIssues(state, { pins: {}, now: NOW })['daemon:dense'], undefined)
  assert.ok(evaluateHealthIssues(state, {
    pins: { dense: { session: 'dense-live' } }, now: NOW,
  })['daemon:dense'])
  assert.deepEqual([...ignoredDaemonKeys(state, {})], ['daemon:dense'])
  assert.equal(ignoredDaemonKeys(state, { dense: 'dense-live' }).size, 0)

  state.health.daemons.dense.status = 'running' // crashed: pid gone, not a planned stop
  const crashed = evaluateHealthIssues(state, { pins: {}, now: NOW })['daemon:dense']
  assert.ok(crashed)
  assert.match(crashed.body, /daemon dense tick is stale/)
})

test('retiring a stopped daemon closes its old episode silently, without recovery', () => {
  const state = {
    health: {
      daemons: {
        dense: { pid_alive: false, status: 'stopped', last_tick_at: NOW - HEALTH_STALE_MS - 1 },
      },
      episodes: { 'daemon:dense': { since: NOW - 60_000, kind: 'daemon', project: 'dense',
        recovery: 'daemon dense recovered: tick is fresh again' } },
    },
  }
  const issues = evaluateHealthIssues(state, { pins: {}, now: NOW })
  const ignored = ignoredDaemonKeys(state, {})
  assert.deepEqual(reconcileHealthEpisodes(state, issues, NOW, { ignored }), [])
  assert.equal(state.health.episodes['daemon:dense'].cleared, true)
  assert.equal(state.health.episodes['daemon:dense'].clearedAt, NOW)
  assert.deepEqual(reconcileHealthEpisodes(state, issues, NOW + 1000, { ignored }), [])
})

test('bridge pump silently clears a retired dense episode and does not toast', () => {
  const home = tmpHome()
  let now = NOW
  writeState(home, {
    health: {
      updatedAt: now,
      daemons: {
        dense: { pid_alive: false, status: 'stopped', last_tick_at: now - HEALTH_STALE_MS - 1 },
      },
      streams: {},
      episodes: {
        'daemon:dense': { since: now - 60_000, kind: 'daemon', project: 'dense',
          recovery: 'daemon dense recovered: tick is fresh again' },
      },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const notices = []
  const bridge = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now,
    notify: (note) => notices.push(note),
  })
  bridge.pump()
  assert.deepEqual(notices, [])
  assert.equal(bridge.state.health.episodes['daemon:dense'].cleared, true)
  assert.equal(readState(home).health.episodes['daemon:dense'].clearedAt, now)
  bridge.stop()
})

test('only the stream owner evaluates health; a non-owner leaves episodes and toasts alone', () => {
  const home = tmpHome()
  let now = NOW
  let ownerLives = true
  const runtime = { lab: { connected: true, stable: true, last_line_at: now } }
  writeState(home, {
    health: {
      updatedAt: now, streams: {}, episodes: {},
      daemons: { dense: {
        project: 'dense', id: 'dense-run', pid_alive: true, status: 'running',
        last_tick_at: now - HEALTH_STALE_MS - 1000,
      } },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const ownerNotices = []
  const otherNotices = []
  const owner = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now, log: () => {},
    getStreamHealth: () => (ownerLives ? runtime : null),
    notify: (note) => ownerNotices.push(note),
  })
  const other = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now, log: () => {},
    getStreamHealth: () => (ownerLives ? null : runtime),
    notify: (note) => otherNotices.push(note),
  })
  owner.pump()
  assert.equal(ownerNotices.length, 1)
  assert.match(ownerNotices[0].body, /daemon dense tick is stale/)
  assert.equal(owner.state.health.episodes['daemon:dense'].clearedAt, undefined)

  const before = readState(home).health
  other.pump()
  other.pump()
  const after = readState(home).health
  assert.deepEqual(after, before, 'a non-owner must not refresh or reconcile shared health state')
  assert.deepEqual(otherNotices, [])
  assert.equal(other.healthEpochStarted, false)
  assert.equal(other.healthStartedAt, 0)
  owner.pump()
  assert.equal(ownerNotices.length, 1, 'the owner must keep its active episode')

  // Real recovery: a fresh owner tick closes the episode to a tombstone once.
  now += 1000
  runtime.lab.last_line_at = now
  owner.state.health.daemons.dense.last_tick_at = now - 1000
  owner.saveState()
  owner.pump()
  assert.equal(ownerNotices.length, 2)
  assert.equal(ownerNotices[1].title, 'WakeyWakey health recovered')
  assert.equal(readState(home).health.episodes['daemon:dense'].clearedAt, now)

  // Old owner is gone; the other live host takes over and does not repeat it.
  ownerLives = false
  other.pump()
  other.pump()
  assert.deepEqual(otherNotices, [])
  assert.equal(readState(home).health.episodes['daemon:dense'].clearedAt, now)

  // A genuinely newer stale observation has a different fingerprint and opens
  // a new episode (two seconds after the previous fresh tick).
  now += 2000
  runtime.lab.last_line_at = now
  other.loadState()
  other.state.health.daemons.dense.last_tick_at = now - HEALTH_STALE_MS - 1000
  other.saveState()
  other.pump()
  assert.equal(otherNotices.length, 1)
  assert.equal(otherNotices[0].title, 'WakeyWakey health')
  assert.equal(readState(home).health.episodes['daemon:dense'].clearedAt, undefined)
  owner.stop()
  other.stop()
})

test('a cleared episode cannot reopen for the same observation; a new incarnation does', () => {
  const state = {
    health: { daemons: {
      dense: { id: 'dense-run', status: 'running', last_tick_at: NOW - HEALTH_STALE_MS - 1000 },
    } },
  }
  const issues = evaluateHealthIssues(state, { now: NOW })
  assert.equal(issues['daemon:dense'].fingerprint, 'daemon|dense|dense-run|running|1799999399')
  assert.equal(reconcileHealthEpisodes(state, issues, NOW).length, 1)
  const recovered = reconcileHealthEpisodes(state, {}, NOW + 1000)
  assert.equal(recovered.length, 1)
  assert.equal(recovered[0].active, false)
  const closed = state.health.episodes['daemon:dense']
  assert.equal(closed.cleared, true)
  assert.equal(closed.clearedAt, NOW + 1000)
  assert.ok(closed.fingerprint, 'the tombstone remembers the exact observation it closed')

  assert.deepEqual(reconcileHealthEpisodes(state, issues, NOW + 2000), [],
    'same stale snapshot is not a second incident')
  assert.equal(state.health.episodes['daemon:dense'].clearedAt, NOW + 1000)

  state.health.daemons.dense.last_tick_at = NOW + 2000 - HEALTH_STALE_MS - 1000
  const freshFailure = evaluateHealthIssues(state, { now: NOW + 2000 })
  assert.notEqual(freshFailure['daemon:dense'].fingerprint, issues['daemon:dense'].fingerprint)
  const reopened = reconcileHealthEpisodes(state, freshFailure, NOW + 2000)
  assert.equal(reopened.length, 1)
  assert.equal(reopened[0].active, true)
  assert.equal(state.health.episodes['daemon:dense'].clearedAt, undefined)
  assert.equal(state.health.episodes['daemon:dense'].fingerprint, freshFailure['daemon:dense'].fingerprint)
})

test('mixed plugin versions: a new host leaves a legacy owner episode and its notification alone', () => {
  const home = tmpHome()
  const now = NOW
  // Shape written by the old in-memory desktop plugin: no fingerprint and no
  // cleared marker. Its owner still believes the retired daemon is stale.
  writeState(home, {
    health: {
      updatedAt: now, streams: {}, episodes: {
        'daemon:dense': {
          since: now - 60_000, kind: 'daemon', project: 'dense',
          recovery: 'daemon dense recovered: tick is fresh again',
        },
      },
      daemons: { dense: {
        project: 'dense', id: 'dense-stopped', pid_alive: false, status: 'stopped',
        last_tick_at: now - HEALTH_STALE_MS - 60_000,
      } },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const notices = []
  const newNonOwner = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now, notify: (note) => notices.push(note),
    getStreamHealth: () => null,
  })
  newNonOwner.loadState()
  const before = JSON.parse(JSON.stringify(newNonOwner.state.health))
  newNonOwner.pump()
  newNonOwner.pump()
  assert.deepEqual(notices, [], 'new non-owner never clears or re-notifies the legacy episode')
  assert.deepEqual(readState(home).health, before)
  assert.ok(readState(home).health.episodes['daemon:dense'],
    'legacy code sees the existing truthy episode and does not consider it new')
  newNonOwner.stop()
})

test('a canonical registration keeps a stopped daemon unhealthy even without the pin mirror', () => {
  const home = tmpHome()
  const now = NOW
  writeState(home, {
    health: {
      updatedAt: now, streams: {}, episodes: {},
      daemons: {
        dense: { pid_alive: false, status: 'stopped', last_tick_at: now - HEALTH_STALE_MS - 1 },
      },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    dense: { session: 'session-dense', workspace: 'D:\\workspace\\DenseAnalysis' },
  }))
  const notices = []
  const bridge = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now,
    notify: (note) => notices.push(note),
  })
  bridge.pump()
  assert.equal(notices.length, 1)
  assert.match(notices[0].body, /daemon dense tick is stale/)
  bridge.stop()
})

test('every successful health toast dispatch is logged and a refused one is still a failure', () => {
  const home = tmpHome()
  const now = NOW
  writeState(home, {
    health: {
      updatedAt: now, streams: {}, episodes: {},
      daemons: {
        dense: { pid_alive: true, status: 'running', last_tick_at: now - 601_000 },
      },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const notices = []
  const logs = []
  const bridge = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now, log: (line) => logs.push(line),
    notify: (note) => { notices.push(note); return true },
  })
  bridge.pump()
  assert.equal(notices.length, 1)
  const sent = logs.filter((line) => line.startsWith('health notify:'))
  assert.equal(sent.length, 1)
  assert.match(sent[0], /daemon dense tick is stale: last tick 10m1s ago/)
  assert.equal(logs.filter((line) => line.startsWith('health notify failed:')).length, 0)
  bridge.stop()

  const refusedHome = tmpHome()
  writeState(refusedHome, {
    health: {
      updatedAt: now, streams: {}, episodes: {},
      daemons: {
        dense: { pid_alive: true, status: 'running', last_tick_at: now - 601_000 },
      },
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const refusedLogs = []
  const refused = new WakeyBridge({
    home: refusedHome, getAgent: () => undefined, now: () => now,
    log: (line) => refusedLogs.push(line), notify: () => false,
  })
  refused.pump()
  assert.equal(refusedLogs.filter((line) => line.startsWith('health notify failed:')).length, 1)
  assert.equal(refusedLogs.filter((line) => line.startsWith('health notify:')).length, 0)
  refused.stop()
})

test('a launch_failed wake is not a holdable success', () => {
  const bridge = new WakeyBridge({ home: tmpHome(), getAgent: () => undefined })
  assert.equal(bridge._isSuccessEvent({
    rule: 'launch_failed', label: 'launch_failed', job_name: 'smoke_missing',
    digest: '[wakey] launch_failed da_smoke_missing: docker: executable file not found',
    evidence: { docker_rc: 127, cleanup: 'removed' },
  }), false)
})

test('episode reconciliation opens once and closes once', () => {
  const state = { health: {} }
  const issue = {
    k: { kind: 'stream', title: 'WakeyWakey health', body: 'stale', recovery: 'recovered' },
  }
  let notes = reconcileHealthEpisodes(state, issue, NOW)
  assert.equal(notes.length, 1)
  assert.equal(notes[0].active, true)
  assert.equal(state.health.episodes.k.since, NOW)
  assert.equal(reconcileHealthEpisodes(state, issue, NOW + 1000).length, 0)
  notes = reconcileHealthEpisodes(state, {}, NOW + 2000)
  assert.equal(notes.length, 1)
  assert.equal(notes[0].active, false)
  assert.equal(notes[0].body, 'recovered')
  assert.equal(state.health.episodes.k.cleared, true)
  assert.equal(state.health.episodes.k.clearedAt, NOW + 2000)
  assert.equal(reconcileHealthEpisodes(state, {}, NOW + 3000).length, 0)
})

test('a stale daemon toasts the user once, survives restart, and notifies recovery once', () => {
  const home = tmpHome()
  let now = NOW
  const notices = []
  writeState(home, {
    health: {
      updatedAt: now,
      daemons: { dense: { pid_alive: true, status: 'running', last_tick_at: now - 601_000 } },
      streams: {}, episodes: {},
    },
    liveSessions: [], pending: {}, workspacePending: [], held: {},
  })
  const agent = new FakeAgent()
  const options = {
    home, getAgent: () => agent, listSessions: () => [], now: () => now,
    notify: (note) => notices.push(note),
  }
  const bridge = new WakeyBridge(options)
  bridge.pump()
  assert.equal(notices.length, 1)
  assert.match(notices[0].body, /daemon dense tick is stale: last tick 10m1s ago/)
  assert.equal(agent.received.length, 0, 'a health notice is not an agent wake')
  bridge.pump()
  assert.equal(notices.length, 1)
  bridge.stop()

  const restarted = new WakeyBridge(options)
  restarted.pump()
  assert.equal(notices.length, 1, 'restart must not repeat the active episode')
  now += 1000
  restarted.state.health.daemons.dense.last_tick_at = now - 1000
  restarted.saveState()
  restarted.pump()
  assert.equal(notices.length, 2)
  assert.equal(notices[1].title, 'WakeyWakey health recovered')
  assert.match(notices[1].body, /daemon dense recovered/)
  restarted.pump()
  assert.equal(notices.length, 2, 'a healthy tick sends no second recovery')
  now += 601_000
  restarted.state.health.daemons.dense.last_tick_at = now - 601_000
  restarted.saveState()
  restarted.pump()
  assert.equal(notices.length, 3, 'a later episode notifies again')
  assert.equal(restarted.state.health.episodes['daemon:dense'].since, now)
  assert.equal(agent.received.length, 0)
  restarted.stop()
})

test('a stale connected stream toasts once and reconnect attempts do not refresh it', () => {
  const home = tmpHome()
  let now = NOW
  let runtime = { lab: { connected: true, last_line_at: now } }
  const notices = []
  const bridge = new WakeyBridge({
    home, getAgent: () => undefined, now: () => now,
    getStreamHealth: () => runtime, notify: (note) => notices.push(note),
  })
  bridge.pump()
  assert.equal(notices.length, 0)
  assert.equal(bridge.state.health.streams.lab.last_line_at, now)
  now += HEALTH_STALE_MS
  bridge.pump()
  assert.equal(notices.length, 0, 'exactly 10 minutes is not stale')
  now += 1
  bridge.pump()
  assert.equal(notices.length, 1)
  assert.match(notices[0].body, /stream lab is stale: no data for 10m1s/)
  // A reconnect that still receives no bytes leaves the old last-line time.
  runtime = { lab: { connected: false, last_line_at: runtime.lab.last_line_at } }
  now += 60_000
  bridge.pump()
  assert.equal(notices.length, 1)
  assert.equal(bridge.state.health.streams.lab.connected, false)
  // Recovery is the first real data line, not merely another connect attempt.
  runtime = { lab: { connected: true, last_line_at: now } }
  now += 1000
  bridge.pump()
  assert.equal(notices.length, 2)
  assert.equal(notices[1].title, 'WakeyWakey health recovered')
  assert.match(notices[1].body, /stream lab recovered/)
  bridge.pump()
  assert.equal(notices.length, 2)
  bridge.stop()
})

test('RemoteStreams health timestamps real bytes, not connects or reconnects', () => {
  const home = tmpHome()
  let now = NOW
  const children = []
  const spawn = () => {
    const child = new EventEmitter()
    child.stdout = new EventEmitter()
    child.stderr = new EventEmitter()
    child.kill = () => child.emit('exit', 0, null)
    children.push(child)
    return child
  }
  const stream = new RemoteStreams({
    home,
    remotes: { lab: { ssh: 'lab', dir: '/data/michael/wakeywakey',
      home: '/data/michael/wakeywakey/state', python: 'python3' } },
    onEvent: () => {}, onDelivered: () => {}, spawn, now: () => now,
    setTimer: () => ({}), clearTimer: () => {}, log: () => {},
  })
  stream.connect('lab')
  assert.deepEqual(stream.health().lab, {
    connected: true, last_line_at: 0, last_connected_at: NOW,
  })
  now += 5000
  children[0].stdout.emit('data', Buffer.from('\n'))
  assert.equal(stream.health().lab.last_line_at, NOW + 5000)
  now += 5000
  children[0].emit('exit', 1, null)
  assert.equal(stream.health().lab.connected, false)
  assert.equal(stream.health().lab.last_line_at, NOW + 5000)
  // A fresh connect is recorded, but it does not pretend data arrived.
  stream.connect('lab')
  const h = stream.health().lab
  assert.equal(h.connected, true)
  assert.equal(h.last_connected_at, NOW + 10_000)
  assert.equal(h.last_line_at, NOW + 5000)
})

test('repeated reconnects are unhealthy, then stable data clears it', () => {
  const home = tmpHome()
  let now = NOW
  let nextTimer = 0
  const timers = new Map()
  const setTimer = (fn, ms) => {
    const handle = { id: ++nextTimer, fn, ms }
    timers.set(handle.id, handle)
    return handle
  }
  const clearTimer = (handle) => { timers.delete(handle.id) }
  const children = []
  const stream = new RemoteStreams({
    home, hostId: 'health-host', remotes: { lab: { ssh: 'lab', dir: '/data/michael/wakeywakey',
      home: '/data/michael/wakeywakey/state', pyz: '/tmp/wakey.pyz', python: 'python3' } },
    onEvent: () => {}, spawn: () => {
      const child = new EventEmitter()
      child.stdout = new EventEmitter()
      child.stderr = new EventEmitter()
      child.killed = false
      child.kill = () => {
        if (child.killed) return
        child.killed = true
        setImmediate(() => child.emit('exit', 0, null))
      }
      children.push(child)
      return child
    }, now: () => now, setTimer, clearTimer, random: () => 0, log: () => {},
  })
  const reconnect = () => {
    const handle = [...timers.values()].find((item) => item.ms < 2000)
    assert.ok(handle, 'a reconnect was scheduled')
    timers.delete(handle.id)
    handle.fn()
  }
  stream.start()
  assert.equal(stream.health().lab.unhealthy, false)
  children[0].emit('exit', 1, null)
  assert.equal(stream.health().lab.reconnects, 1)
  assert.equal(stream.health().lab.unhealthy, false)
  now += 1000
  reconnect()
  children[1].emit('exit', 1, null)
  const twice = stream.health().lab
  assert.equal(twice.stable, false)
  assert.equal(twice.reconnects, 2)
  assert.equal(twice.unhealthy, true)
  assert.equal(twice.unstable_since, NOW)
  // A third connection which actually carries bytes becomes stable after60 s.
  now += 1000
  reconnect()
  children[2].stdout.emit('data', Buffer.from('{"type":"keepalive"}\n'))
  now += 60_000
  const stable = stream.health().lab
  assert.equal(stable.stable, true)
  assert.equal(stable.unhealthy, false)
  assert.equal(stable.reconnects, 0)
  assert.equal(stable.unstable_since, 0)
  stream.stop()
})

test('stream health toasts once only after ten minutes unstable, then once on recovery', () => {
  const stream = {
    connected: true, stable: false, unhealthy: true, reconnects: 2,
    unstable_since: NOW, last_line_at: NOW,
  }
  const state = { health: { episodes: {}, streams: { lab: stream } } }
  let now = NOW + HEALTH_STALE_MS
  let issues = evaluateHealthIssues(state, { now })
  assert.equal(issues['stream:lab'], undefined, 'exactly ten minutes is not enough')
  assert.deepEqual(reconcileHealthEpisodes(state, issues, now), [])
  now += 1
  issues = evaluateHealthIssues(state, { now })
  assert.match(issues['stream:lab'].body, /unhealthy: 2 reconnect\(s\), no stable stream for 10m1s/)
  assert.equal(reconcileHealthEpisodes(state, issues, now).length, 1)
  assert.equal(reconcileHealthEpisodes(state, issues, now + 1000).length, 0)
  stream.stable = true
  stream.unhealthy = false
  issues = evaluateHealthIssues(state, { now: now + 2000 })
  assert.equal(issues['stream:lab'], undefined)
  const recovery = reconcileHealthEpisodes(state, issues, now + 2000)
  assert.equal(recovery.length, 1)
  assert.equal(recovery[0].title, 'WakeyWakey health recovered')
  assert.equal(reconcileHealthEpisodes(state, issues, now + 3000).length, 0)
})

test('a workspace wake waiting on an offline pin toasts only the user, then recovery', () => {
  const home = tmpHome()
  let now = NOW
  const pin = 'session-pin'
  const workspace = path.join(home, 'DenseAnalysis')
  fs.writeFileSync(path.join(home, 'session-pins.json'), JSON.stringify({ dense: pin }))
  writeState(home, {
    health: {
      updatedAt: now, episodes: {},
      daemons: { dense: { pid_alive: true, status: 'running', last_tick_at: now } },
      streams: { lab: { connected: true, last_line_at: now } },
    },
    liveSessions: [],
    workspacePending: [{
      id: 'm1', seq: 9, project: 'dense', ts: new Date(now).toISOString(),
      target: `workspace:${workspace}`,
    }],
    pending: {}, held: {},
  })
  const agent = new FakeAgent()
  const notices = []
  let live = []
  const bridge = new WakeyBridge({
    home, getAgent: () => agent, listSessions: () => live, now: () => now,
    notify: (note) => notices.push(note), coalesceSeconds: 0,
  })
  bridge.pump()
  assert.equal(notices.length, 1)
  assert.match(notices[0].body, /1 wake\(s\) for dense pending: pinned session session-pin is not live/)
  assert.equal(agent.received.length, 0)
  assert.equal(bridge.state.workspacePending.length, 1)
  bridge.pump()
  assert.equal(notices.length, 1)
  live = [{ id: pin, cwd: workspace }]
  now += 1000
  bridge.pump()
  assert.equal(notices.length, 2)
  assert.equal(notices[1].title, 'WakeyWakey health recovered')
  assert.match(notices[1].body, /pending wakes for dense recovered/)
  assert.equal(bridge.state.workspacePending.length, 0)
  bridge.stop()
})

test('dry run records no delivery timestamp', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = new WakeyBridge({
    home, getAgent: () => agent, pollMs: 10, coalesceSeconds: 0.01, dryRun: true,
  })
  bridge.start()
  try {
    appendedEvent(home, success('session-a', 'dry-job', 1))
    await waitFor(() => bridge.state.delivered.includes('dry-job:1'))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.lastDeliveryAt, 0)
  } finally {
    bridge.stop()
  }
})

test('a real delivery records lastDeliveryAt', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = new WakeyBridge({
    home, getAgent: () => agent, pollMs: 10, coalesceSeconds: 0.01,
  })
  bridge.start()
  try {
    appendedEvent(home, {
      ...success('session-a', 'real-job', 2), id: 'real-job:2:failed',
      type: 'finished', label: 'exception', digest: '[wakey] real-job failed',
    })
    await waitFor(() => agent.received.length === 1)
    assert.ok(bridge.state.lastDeliveryAt > 0)
    assert.equal(readState(home).lastDeliveryAt, bridge.state.lastDeliveryAt)
  } finally {
    bridge.stop()
  }
})

test('held-release delivery log prints the held rows\' seq numbers', async () => {
  const home = tmpHome()
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', 'dense.json'), JSON.stringify(
    { wake_policy: { successes: 'hold', max_hold_min: 0.002 } }))
  const agent = new FakeAgent()
  const lines = []
  const bridge = new WakeyBridge({
    home, getAgent: () => agent, pollMs: 10, coalesceSeconds: 0.01,
    log: (line) => lines.push(line),
  })
  bridge.start()
  try {
    appendedEvent(home, success('session-a', 'job-a', 507))
    appendedEvent(home, success('session-a', 'job-b', 508))
    await waitFor(() => agent.received.length === 1, 5000)
    const followup = lines.find((line) => line.startsWith('followup:'))
    assert.match(followup, /\[held#507, held#508\]/)
    assert.doesNotMatch(followup, /_project-dense#\?/)
  } finally {
    bridge.stop()
  }
})

test('a bridge epoch starts before its first keepalive and empty keepalives count', () => {
  const home = tmpHome()
  let now = NOW
  writeState(home, {
    health: {
      updatedAt: now - 500,
      daemons: { dense: {
        project: 'dense', pid_alive: true, status: 'running',
        last_tick_at: now - 1000, seen_at: now - 500,
      } },
      streams: {}, episodes: {},
    },
  })
  const bridge = new WakeyBridge({ home, getAgent: () => undefined, now: () => now })
  bridge.pump()
  assert.equal(bridge.state.health.startedAt, NOW)
  assert.equal(bridge.state.health.lastKeepaliveAt, 0)
  assert.ok(bridge.state.health.daemons.dense, 'old telemetry remains available to episode alerts')

  now += 3000
  bridge.observeKeepalive('lab', { type: 'keepalive', daemons: [] })
  assert.equal(bridge.state.health.lastKeepaliveAt, NOW + 3000)
  assert.deepEqual(bridge.state.health.daemons, {}, 'an empty keepalive replaces the old snapshot')
  assert.equal(readState(home).health.lastKeepaliveAt, NOW + 3000)

  now += 3000
  bridge.observeKeepalive('lab', {
    type: 'keepalive',
    daemons: [{ project: 'dense', id: 'd-new', pid: 42, pid_alive: true,
      status: 'running', mode: 'shadow', shadow: true, poll_s: 5, age_s: 1 }],
  })
  assert.equal(bridge.state.health.lastKeepaliveAt, NOW + 6000)
  assert.equal(bridge.state.health.daemons.dense.id, 'd-new')
  assert.equal(bridge.state.health.daemons.dense.last_tick_at, NOW + 5000)

  now += 2000
  const restarted = new WakeyBridge({ home, getAgent: () => undefined, now: () => now })
  restarted.pump()
  assert.equal(restarted.state.health.startedAt, NOW + 8000)
  assert.equal(restarted.state.health.lastKeepaliveAt, 0)
  bridge.stop()
  restarted.stop()
})

test('Windows toast xml escapes text and the script hides all PowerShell quoting in base64', () => {
  const note = { title: 'Wakey & <health>', body: '"daemon" \'stale\'' }
  const xml = toastXml(note)
  assert.match(xml, /Wakey &amp; &lt;health&gt;/)
  assert.match(xml, /&quot;daemon&quot; &apos;stale&apos;/)
  const script = toastScript(note)
  assert.match(script, /ToastNotificationManager/)
  const encodedXml = script.match(/FromBase64String\('([^']+)'\)/)[1]
  assert.equal(Buffer.from(encodedXml, 'base64').toString('utf8'), xml)
})

test('Windows toast spawns hidden PowerShell without opening a window or touching an agent', () => {
  const calls = []
  const child = { unrefd: false, on() {}, unref() { this.unrefd = true } }
  const spawn = (...args) => { calls.push(args); return child }
  const sent = showWindowsToast(
    { title: 'WakeyWakey health', body: 'stream lab is stale' },
    { platform: 'win32', spawn },
  )
  assert.equal(sent, true)
  assert.equal(calls.length, 1)
  const [command, args, options] = calls[0]
  assert.equal(command, 'powershell.exe')
  assert.ok(args.includes('-NoProfile'))
  assert.ok(args.includes('-WindowStyle'))
  assert.equal(args.at(-2), '-EncodedCommand')
  const script = Buffer.from(args.at(-1), 'base64').toString('utf16le')
  assert.match(script, /ToastNotificationManager/)
  const encodedXml = script.match(/FromBase64String\('([^']+)'\)/)[1]
  assert.match(Buffer.from(encodedXml, 'base64').toString('utf8'), /stream lab is stale/)
  assert.equal(options.windowsHide, true)
  assert.equal(options.stdio, 'ignore')
  assert.equal(child.unrefd, true)
  assert.equal(showWindowsToast({ title: 'x', body: 'y' }, { platform: 'linux', spawn }), false)
  assert.equal(calls.length, 1)
})
