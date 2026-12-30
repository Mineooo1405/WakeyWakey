import './workspace-guard.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  MESSAGE_HEADER,
  WakeyBridge,
  acquireLockFile,
  capKey,
  effectiveWakePolicy,
  releaseLockFile,
} from '../wakey-bridge.js'

function tmpHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-dsh-'))
}

function tempWorkspace(home) {
  return path.join(home, 'CD-QueryPredict')
}

function appendEvent(home, event) {
  fs.appendFileSync(path.join(home, 'events.jsonl'), JSON.stringify(event) + '\n')
}

let counter = 0
function makeEvent(session, job, extra = {}) {
  counter += 1
  // same shape as the server's one builder: job + stream seq
  return {
    id: `${job}:${extra.seq ?? counter}`,
    ts: new Date().toISOString(),
    job,
    session,
    type: 'finished',
    status: 'failed',
    digest: `wakey job ${job}\nstatus: failed`,
    ...extra,
  }
}

class FakeAgent {
  constructor(status = 'idle') {
    this.status = status
    this.received = []
  }
  followup(message) {
    this.received.push({ via: 'followup', message })
  }
  steer(message) {
    this.received.push({ via: 'steer', message })
  }
}

function textOf(message) {
  return message.content.map((part) => part.text || '').join('\n')
}

async function waitFor(check, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (check()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error('timed out waiting for condition')
}

function makeBridge(home, agents, overrides = {}) {
  const bridge = new WakeyBridge({
    home,
    getAgent: (session) => agents.get(session),
    pollMs: 10,
    coalesceSeconds: 0.05,
    ...overrides,
  })
  return bridge
}

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const wakeyPython = process.env.WAKEY_TEST_PYTHON || (process.platform === 'win32'
  ? path.join(repoRoot, '.venv', 'Scripts', 'python.exe')
  : path.join(repoRoot, '.venv', 'bin', 'python'))
const e2eSkip = fs.existsSync(wakeyPython)
  ? false : `real CLI test needs WAKEY_TEST_PYTHON or ${wakeyPython}`

function runWakeyCli(home, sessionId, args, cwd = repoRoot) {
  const inherited = process.env.PYTHONPATH
  const env = {
    ...process.env,
    WAKEY_HOME: home,
    DSH_SESSION_ID: sessionId,
    PYTHONPATH: path.join(repoRoot, 'src') + (inherited ? path.delimiter + inherited : ''),
  }
  return execFileSync(wakeyPython, ['-m', 'wakey', ...args], {
    cwd, env, encoding: 'utf8',
  })
}

test('routes an event to its own session only', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const b = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-b', b]])
  appendEvent(home, makeEvent('session-a', 'j1'))
  const bridge = makeBridge(home, agents)
  bridge.start()
  try {
    await waitFor(() => a.received.length === 1)
    assert.equal(b.received.length, 0)
    const text = textOf(a.received[0].message)
    assert.ok(text.startsWith(MESSAGE_HEADER))
    assert.match(text, /wakey job j1/)
    assert.equal(a.received[0].message.source.kind, 'wakey-event')
  } finally {
    bridge.stop()
  }
})

function savedHeld(home, project) {
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(home, 'wakey-plugin-state.json'), 'utf8'))
    return (raw.held && raw.held[project]) || []
  } catch {
    return []
  }
}

function writePolicy(home, project, policy) {
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', `${project}.json`), JSON.stringify({
    wake_policy: policy,
  }))
}

function drainEvent(seq) {
  return {
    id: `drain:${seq}`, seq, ts: new Date().toISOString(), job: 'dense', session: 'session-a',
    project: 'dense', type: 'monitor', rule: 'queue_empty', label: 'queue_empty',
    digest: '[wakey] queue_empty: no da_* container for 10 min (watcher drained)',
  }
}

test('three held successes survive a plugin restart and release as one wake with three rows', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const agent = new FakeAgent()
  const first = makeBridge(home, new Map([['session-a', agent]]))
  first.start()
  try {
    for (let index = 1; index <= 3; index += 1) {
      appendEvent(home, successEvent('session-a', `job-${index}`, { seq: index }))
    }
    await waitFor(() => savedHeld(home, 'dense').length === 3)
    assert.equal(agent.received.length, 0)
  } finally {
    first.stop()
  }
  const second = makeBridge(home, new Map([['session-a', agent]]))
  second.start()
  try {
    appendEvent(home, drainEvent(4))
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /held successes \(3\):/)
    for (let index = 1; index <= 3; index += 1) {
      assert.match(text, new RegExp(`job-${index}#${index}`))
    }
    await new Promise((resolve) => setTimeout(resolve, 200))
    assert.equal(agent.received.length, 1)
    assert.equal(savedHeld(home, 'dense').length, 0)
  } finally {
    second.stop()
  }
})

test('held successes release once at startup after max_hold_min passed while the plugin was down', async () => {
  const home = tmpHome()
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', 'dense.json'), JSON.stringify(
    { wake_policy: { successes: 'hold', max_hold_min: 0.002 } }))
  const agent = new FakeAgent()
  const first = makeBridge(home, new Map([['session-a', agent]]))
  first.start()
  try {
    appendEvent(home, successEvent('session-a', 'sleep-job', { seq: 1 }))
    await waitFor(() => savedHeld(home, 'dense').length === 1)
    assert.equal(agent.received.length, 0)
  } finally {
    first.stop()
  }
  await new Promise((resolve) => setTimeout(resolve, 220))
  const second = makeBridge(home, new Map([['session-a', agent]]))
  second.start()
  try {
    await waitFor(() => agent.received.length === 1, 3000)
    const text = textOf(agent.received[0].message)
    assert.match(text, /held successes \(1\):/)
    assert.match(text, /sleep-job#1/)
    await new Promise((resolve) => setTimeout(resolve, 250))
    assert.equal(agent.received.length, 1)
  } finally {
    second.stop()
  }
})

test('a held success released before a plugin restart is not sent again', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const agent = new FakeAgent()
  const first = makeBridge(home, new Map([['session-a', agent]]))
  first.start()
  try {
    appendEvent(home, successEvent('session-a', 'once-job', { seq: 1 }))
    await waitFor(() => savedHeld(home, 'dense').length === 1)
    appendEvent(home, drainEvent(2))
    await waitFor(() => agent.received.length === 1)
    assert.match(textOf(agent.received[0].message), /held successes \(1\):/)
  } finally {
    first.stop()
  }
  const second = makeBridge(home, new Map([['session-a', agent]]))
  second.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 400))
    assert.equal(agent.received.length, 1)
    assert.equal(savedHeld(home, 'dense').length, 0)
  } finally {
    second.stop()
  }
})

test('idle agent gets followup, busy agent gets steer', async () => {
  const home = tmpHome()
  const idle = new FakeAgent('idle')
  const busy = new FakeAgent('running')
  const agents = new Map([['session-idle', idle], ['session-busy', busy]])
  appendEvent(home, makeEvent('session-idle', 'j-idle'))
  appendEvent(home, makeEvent('session-busy', 'j-busy'))
  const bridge = makeBridge(home, agents)
  bridge.start()
  try {
    await waitFor(() => idle.received.length === 1 && busy.received.length === 1)
    assert.equal(idle.received[0].via, 'followup')
    assert.equal(busy.received[0].via, 'steer')
  } finally {
    bridge.stop()
  }
})

test('coalesces events arriving inside the window into one message', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  appendEvent(home, makeEvent('session-a', 'j-one'))
  appendEvent(home, makeEvent('session-a', 'j-two'))
  const bridge = makeBridge(home, agents, { coalesceSeconds: 0.2 })
  bridge.start()
  try {
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /wakey job j-one/)
    assert.match(text, /wakey job j-two/)
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(agent.received.length, 1, 'no second message for the same batch')
  } finally {
    bridge.stop()
  }
})

test('two events with the same timestamp but different seq are both delivered', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const ts = '2026-12-10T08:43:00.000Z'
  appendEvent(home, makeEvent('session-a', 'm1', { ts, seq: 29, rule: 'container_exited',
    type: 'monitor', digest: 'da_a exit=1' }))
  appendEvent(home, makeEvent('session-a', 'm1', { ts, seq: 30, rule: 'container_exited',
    type: 'monitor', digest: 'da_b exit=1' }))
  const bridge = makeBridge(home, new Map([['session-a', agent]]), { coalesceSeconds: 0.2 })
  bridge.start()
  try {
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /da_a exit=1/)
    assert.match(text, /da_b exit=1/)
  } finally {
    bridge.stop()
  }
})

test('keeps events pending for an unknown session and delivers after it appears', async () => {
  const home = tmpHome()
  const agents = new Map()
  appendEvent(home, makeEvent('session-later', 'j-pend'))
  const bridge = makeBridge(home, agents)
  bridge.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(bridge.state.pending['session-later'].length, 1)
    const agent = new FakeAgent()
    agents.set('session-later', agent)
    bridge.pump()
    await waitFor(() => agent.received.length === 1)
    assert.match(textOf(agent.received[0].message), /wakey job j-pend/)
  } finally {
    bridge.stop()
  }
})

test('caps wakes per job per hour and sends one cap note', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  const bridge = makeBridge(home, agents, { coalesceSeconds: 0, capPerHour: 3 })
  bridge.start()
  try {
    for (let index = 1; index <= 5; index += 1) {
      appendEvent(home, makeEvent('session-a', 'j-capped', { digest: `digest ${index}` }))
      bridge.pump()
      await waitFor(() => bridge.state.pending['session-a'].length === 0)
      await new Promise((resolve) => setTimeout(resolve, 20))
    }
    assert.equal(agent.received.length, 4, '3 wakes + 1 cap note')
    assert.match(textOf(agent.received[3].message), /wake cap reached for j-capped/)
    assert.doesNotMatch(textOf(agent.received[3].message), /digest 4/)
    assert.equal(bridge.state.capped['j-capped'], true)
  } finally {
    bridge.stop()
  }
})

test('success events wake by default and only record when disabled', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  const bridge = makeBridge(home, agents, { wakeOnSuccess: false })
  appendEvent(home, makeEvent('session-a', 'j-ok', { status: 'success', digest: 'success digest' }))
  bridge.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 200))
    assert.equal(agent.received.length, 0, 'success is recorded only')
    assert.equal(bridge.state.pending['session-a'].length, 0, 'the event was consumed')
    appendEvent(home, makeEvent('session-a', 'j-bad', { status: 'failed' }))
    bridge.pump()
    await waitFor(() => agent.received.length === 1)
    assert.match(textOf(agent.received[0].message), /wakey job j-bad/)
  } finally {
    bridge.stop()
  }

  const home2 = tmpHome()
  const agent2 = new FakeAgent()
  appendEvent(home2, makeEvent('session-b', 'j-ok', { status: 'success' }))
  const bridge2 = makeBridge(home2, new Map([['session-b', agent2]]))
  bridge2.start()
  try {
    await waitFor(() => agent2.received.length === 1)
  } finally {
    bridge2.stop()
  }
})

test('restart keeps the cursor: no replay and no loss', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  appendEvent(home, makeEvent('session-a', 'j-first'))
  const first = makeBridge(home, agents)
  first.start()
  try {
    await waitFor(() => agent.received.length === 1)
  } finally {
    first.stop()
  }
  appendEvent(home, makeEvent('session-a', 'j-second'))
  const second = makeBridge(home, agents)
  second.start()
  try {
    await waitFor(() => agent.received.length === 2)
    await new Promise((resolve) => setTimeout(resolve, 100))
    assert.equal(agent.received.length, 2, 'the first event is not replayed')
    assert.match(textOf(agent.received[1].message), /wakey job j-second/)
  } finally {
    second.stop()
  }
})

test('ignores events without a session and counts them', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  appendEvent(home, makeEvent('', 'j-manual'))
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 100))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.orphans, 1)
  } finally {
    bridge.stop()
  }
})

test('empty target routes local events through the project registration', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const workspace = tempWorkspace(home)
  fs.mkdirSync(workspace, { recursive: true })
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    mock: { workspace, session: 'session-a' },
  }))
  appendEvent(home, makeEvent('', 'j-routed', { seq: 683, project: 'mock',
    target: '', rule: 'progress_check', label: 'progress_check', type: 'monitor',
    digest: '[wakey] progress_check j-routed: 10%' }))
  const sessions = [{ id: 'session-a', cwd: workspace }]
  const bridge = makeBridge(home, new Map([['session-a', agent]]), {
    listSessions: () => sessions,
  })
  const logs = []
  bridge.log = (message) => logs.push(message)
  bridge.start()
  try {
    await waitFor(() => agent.received.length === 1)
  } finally {
    bridge.stop()
  }
  assert.equal(agent.received.length, 1)
  assert.match(textOf(agent.received[0].message), /progress_check j-routed: 10%/)
  assert.deepEqual(bridge.state.delivered, ['j-routed:683'])
  assert.equal(bridge.state.orphans, 0)
  assert.equal(bridge.state.undeliverable.length, 0)
  assert.ok(logs.some((line) => line.includes(
    'route: project=mock (none) -> session-a reason=registration')))
})

test('an undeliverable wake is logged with its reason and cleared only by delivery', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const event = makeEvent('', 'j-orphan', { seq: 41, project: 'ghost', target: '',
    rule: 'progress_check', label: 'progress_check', type: 'monitor',
    digest: '[wakey] progress_check j-orphan: 4%' })
  appendEvent(home, event)
  const bridge = makeBridge(home, new Map([['session-a', agent]]), {
    listSessions: () => [{ id: 'session-a', cwd: tempWorkspace(home) }],
  })
  const logs = []
  bridge.log = (message) => logs.push(message)
  bridge.start()
  try {
    await waitFor(() => bridge.state.undeliverable.length === 1)
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.orphans, 1)
    const issue = bridge.state.undeliverable[0]
    assert.equal(issue.id, 'j-orphan:41')
    assert.equal(issue.project, 'ghost')
    assert.equal(issue.rule, 'progress_check')
    assert.match(issue.reason, /project 'ghost' has no registration/)
    assert.ok(logs.some((line) => line.includes('undeliverable: id=j-orphan:41')
      && line.includes('project=ghost') && line.includes('rule=progress_check')
      && line.includes("project 'ghost' has no registration")))

    // Redelivery of the same id after the project gets a registration reaches
    // the session and clears the problem; it is not a duplicate wake.
    fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
      ghost: { workspace: tempWorkspace(home), session: 'session-a' },
    }))
    appendEvent(home, event)
    await waitFor(() => agent.received.length === 1)
    assert.equal(bridge.state.undeliverable.length, 0)
    assert.deepEqual(bridge.state.delivered, ['j-orphan:41'])
  } finally {
    bridge.stop()
  }
})

test('does not advance past a partial trailing line', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  fs.appendFileSync(path.join(home, 'events.jsonl'), '{"id":"partial","session":"session-a","job":"j1"')
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 100))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.offset, 0)
  } finally {
    bridge.stop()
  }
})

test('dry run logs the exact message and touches no session', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const logFile = path.join(home, 'wakey-plugin.log')
  appendEvent(home, makeEvent('session-a', 'j1', { seq: 2, digest: 'wakey job j1\nstatus: failed' }))
  const bridge = makeBridge(home, new Map([['session-a', agent]]),
    { dryRun: true, logFile })
  bridge.start()
  try {
    await waitFor(() => bridge.state.delivered.length === 1)
  } finally {
    bridge.stop()
  }
  assert.equal(agent.received.length, 0, 'dry run never calls followup/steer')
  const log = fs.readFileSync(logFile, 'utf8')
  assert.match(log, /dry-run: would followup session-a \[j1#2\]/)
  assert.match(log, /automated job notification/)
  assert.match(log, /status: failed/)
  assert.equal(bridge.state.delivered.length, 1)
})

test('keeps the event pending until the session flush acknowledges, then retries', async () => {
  let clock = Date.now()
  const home = tmpHome()
  const agent = new FakeAgent()
  let flushCalls = 0
  const afterFollowup = async () => {
    flushCalls += 1
    if (flushCalls === 1) throw new Error('persistence not ready')
  }
  appendEvent(home, makeEvent('session-a', 'j-retry', { seq: 5 }))
  const bridge = makeBridge(home, new Map([['session-a', agent]]),
    { afterFollowup, now: () => clock })
  bridge.start()
  try {
    await waitFor(() => bridge.retry.get('session-a')?.attempt === 1)
    assert.equal(bridge.state.delivered.length, 0, 'not acknowledged, so not advanced')
    assert.equal((bridge.state.pending['session-a'] || []).length, 1)
    clock += 5000 // past the 1 s backoff
    bridge.pump()
    await waitFor(() => bridge.state.delivered.length === 1)
    assert.equal(agent.received.length, 2, 'at least once: the duplicate carries the same seq')
    assert.equal(textOf(agent.received[0].message), textOf(agent.received[1].message))
    assert.match(textOf(agent.received[1].message), /j-retry#5/)
  } finally {
    bridge.stop()
  }
})

test('a rejected steer is retried as a followup once the turn is over', async () => {
  let clock = Date.now()
  const home = tmpHome()
  const agent = new FakeAgent('running')
  agent.steer = () => {
    throw new Error('turn already finished')
  }
  appendEvent(home, makeEvent('session-a', 'j-steer'))
  const bridge = makeBridge(home, new Map([['session-a', agent]]), { now: () => clock })
  bridge.start()
  try {
    await waitFor(() => bridge.retry.get('session-a')?.attempt === 1)
    assert.equal(agent.received.length, 0, 'the rejected steer delivered nothing')
    assert.equal(bridge.state.delivered.length, 0)
    // The agent finishes its turn while the event waits: the retry must re-read
    // status and choose followup, not replay the steer.
    agent.status = 'idle'
    clock += 5000
    bridge.pump()
    await waitFor(() => agent.received.length === 1)
    assert.equal(agent.received[0].via, 'followup')
    assert.equal(bridge.state.delivered.length, 1)
  } finally {
    bridge.stop()
  }
})

test('two instances never double-deliver the same event', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  appendEvent(home, makeEvent('session-a', 'j-once'))
  const first = makeBridge(home, agents)
  const second = makeBridge(home, agents)
  first.start()
  second.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 300))
    assert.equal(agent.received.length, 1, 'exactly one delivery across two instances')
  } finally {
    first.stop()
    second.stop()
  }
})

test('a held state lock blocks delivery until it is released', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  appendEvent(home, makeEvent('session-a', 'j-lock'))
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  const lock = acquireLockFile(home)
  assert.ok(lock, 'lock acquired')
  bridge.start()
  try {
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(agent.received.length, 0, 'the holder of the lock owns delivery')
    assert.equal(bridge.state.delivered.length, 0)
  } finally {
    releaseLockFile(lock)
    bridge.stop()
  }
  const third = makeBridge(home, new Map([['session-a', agent]]))
  third.start()
  try {
    await waitFor(() => agent.received.length === 1)
  } finally {
    third.stop()
  }
})

test('pump stays quiet when its own flush holds the state lock', () => {
  const home = tmpHome()
  const bridge = makeBridge(home, new Map())
  const logs = []
  bridge.log = (message) => logs.push(message)
  bridge.flushing.add('session-a')
  bridge.pump()
  assert.equal(logs.filter((line) => line.includes('lock busy')).length, 0)
  assert.equal(bridge.pumping, false)
  bridge.flushing.clear()
  bridge.stop()
})

test('cap follows the loop key across different job ids', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]), { capPerHour: 3 })
  bridge.start()
  try {
    for (let index = 1; index <= 3; index += 1) {
      appendEvent(home, makeEvent('session-a', `job-${index}`, { loop_key: 'loop-x' }))
      await waitFor(() => agent.received.length === index)
    }
    appendEvent(home, makeEvent('session-a', 'job-4', { loop_key: 'loop-x' }))
    await waitFor(() => agent.received.length === 4)
    assert.match(textOf(agent.received[3].message), /wake cap reached for loop-x/)
    assert.ok(!textOf(agent.received[3].message).includes('job-4'), 'capped event body is not sent')
  } finally {
    bridge.stop()
  }
})

test('ignores events targeted at a non-dsh consumer (no wake, no orphan)', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  const bridge = makeBridge(home, agents)
  const consumed = []
  bridge.onDelivered = (events) => consumed.push(...events)
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:1', remote: 'lab', seq: 1, type: 'monitor',
      label: 'stall', target: 'da_orchestrator', job: 'm1' })
    bridge.ingest({ id: 'r:lab:2', remote: 'lab', seq: 2, type: 'finished',
      label: 'failed', job: 'j9', session: 'session-a', digest: 'wakey job j9' })
    bridge.pump()
    await waitFor(() => agent.received.length === 1)
    assert.equal(bridge.state.orphans, 0, 'consumer-targeted event is not an orphan')
    assert.equal(consumed.filter((event) => event.target === 'da_orchestrator').length, 1)
    assert.equal(agent.received.length, 1)
  } finally {
    bridge.stop()
  }
})

test('workspace target goes to the newest live session in that cwd (case/slash-insensitive)', async () => {
  const home = tmpHome()
  const oldAgent = new FakeAgent()
  const newAgent = new FakeAgent()
  const agents = new Map([['session-old', oldAgent], ['session-new', newAgent]])
  const sessions = [
    { id: 'session-old', cwd: tempWorkspace(home) },
    { id: 'session-new', cwd: tempWorkspace(home).replace(/\\/g, '/').toLowerCase() + '/' },
  ]
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:10', remote: 'lab', seq: 10, type: 'monitor',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm10' })
    bridge.pump()
    await waitFor(() => newAgent.received.length === 1)
    assert.equal(oldAgent.received.length, 0)
    assert.match(textOf(newAgent.received[0].message), /m10/)
    assert.equal(bridge.state.workspacePending.length, 0)
    assert.equal(bridge.state.orphans, 0)
  } finally {
    bridge.stop()
  }
})

test('handoff: a workspace event after the new session opens goes to the new session', async () => {
  const home = tmpHome()
  const oldAgent = new FakeAgent()
  const newAgent = new FakeAgent()
  const agents = new Map([['session-old', oldAgent], ['session-new', newAgent]])
  const sessions = [{ id: 'session-old', cwd: tempWorkspace(home) }]
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:11', remote: 'lab', seq: 11, type: 'monitor',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm11' })
    bridge.pump()
    await waitFor(() => oldAgent.received.length === 1)
    sessions.push({ id: 'session-new', cwd: tempWorkspace(home) })
    bridge.ingest({ id: 'r:lab:12', remote: 'lab', seq: 12, type: 'monitor',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm12' })
    bridge.pump()
    await waitFor(() => newAgent.received.length === 1)
    assert.equal(oldAgent.received.length, 1, 'the idle old session gets nothing new')
    assert.match(textOf(newAgent.received[0].message), /m12/)
  } finally {
    bridge.stop()
  }
})

test('workspace target with no live session stays pending until one opens there', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const agents = new Map([['session-a', agent]])
  const sessions = []
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  const consumed = []
  bridge.onDelivered = (events) => consumed.push(...events)
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:13', remote: 'lab', seq: 13, type: 'monitor',
      target: `workspace:${tempWorkspace(home)}`, label: 'queue_empty', job: 'm13' })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 120))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.workspacePending.length, 1, 'event is held, not dropped')
    assert.equal(consumed.filter((event) => event.id === 'r:lab:13').length, 1,
      'the remote cursor may move even while the event is held')
    sessions.push({ id: 'session-a', cwd: tempWorkspace(home) })
    bridge.pump()
    await waitFor(() => agent.received.length === 1)
    assert.equal(bridge.state.workspacePending.length, 0)
    assert.match(textOf(agent.received[0].message), /m13/)
  } finally {
    bridge.stop()
  }
})

test('session: target delivers to that session (unknown id stays pending)', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const agents = new Map([['session-a', a]])
  const bridge = makeBridge(home, agents)
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:14', remote: 'lab', seq: 14, type: 'monitor',
      target: 'session:session-a', label: 'stall', job: 'm14' })
    bridge.pump()
    await waitFor(() => a.received.length === 1)
    assert.match(textOf(a.received[0].message), /m14/)
  } finally {
    bridge.stop()
  }
})

test('sticky: a project wake keeps the session that took the last wake', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const b = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-b', b]])
  const sessions = [{ id: 'session-a', cwd: tempWorkspace(home) }]
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:20', remote: 'lab', seq: 20, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm20' })
    bridge.pump()
    await waitFor(() => a.received.length === 1)
    assert.equal(bridge.state.routes.dense.session, 'session-a')
    sessions.push({ id: 'session-b', cwd: tempWorkspace(home) })
    bridge.ingest({ id: 'r:lab:21', remote: 'lab', seq: 21, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm21' })
    bridge.pump()
    await waitFor(() => a.received.length === 2)
    assert.equal(b.received.length, 0, 'the newer live session does not steal a sticky route')
    assert.match(textOf(a.received[1].message), /m21/)
  } finally {
    bridge.stop()
  }
})

test('sticky: the route moves to the newest live session when the sticky one is dead', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const b = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-b', b]])
  const sessions = [{ id: 'session-a', cwd: tempWorkspace(home) }]
  const logs = []
  const bridge = makeBridge(home, agents, {
    listSessions: () => sessions, log: (message) => logs.push(message),
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:22', remote: 'lab', seq: 22, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm22' })
    bridge.pump()
    await waitFor(() => a.received.length === 1)
    sessions.splice(0, 1)
    agents.delete('session-a')
    sessions.push({ id: 'session-b', cwd: tempWorkspace(home) })
    bridge.ingest({ id: 'r:lab:23', remote: 'lab', seq: 23, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm23' })
    bridge.pump()
    await waitFor(() => b.received.length === 1)
    assert.match(textOf(b.received[0].message), /m23/)
    assert.ok(logs.some((line) => line.includes('route: project=dense session-a -> session-b')
      && line.includes('reason=sticky-dead')), `switch logged: ${logs.join(' | ')}`)
    assert.equal(bridge.state.routes.dense.session, 'session-b')
  } finally {
    bridge.stop()
  }
})

test('pin: session-pins.json overrides sticky and newest-live routing', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const pinned = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-pinned', pinned]])
  const sessions = [
    { id: 'session-a', cwd: tempWorkspace(home) },
    { id: 'session-pinned', cwd: tempWorkspace(home) },
  ]
  fs.writeFileSync(path.join(home, 'session-pins.json'),
    JSON.stringify({ dense: 'session-pinned' }))
  const logs = []
  const bridge = makeBridge(home, agents, {
    listSessions: () => sessions, log: (message) => logs.push(message),
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:24', remote: 'lab', seq: 24, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm24' })
    bridge.pump()
    await waitFor(() => pinned.received.length === 1)
    assert.equal(a.received.length, 0)
    assert.ok(logs.some((line) => line.includes('reason=pin')))
  } finally {
    bridge.stop()
  }
})

test('pin: a pin to a session that is not live holds the event, then delivers to the pin', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const pinned = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-pinned', pinned]])
  const sessions = [{ id: 'session-a', cwd: tempWorkspace(home) }]
  fs.writeFileSync(path.join(home, 'session-pins.json'),
    JSON.stringify({ dense: 'session-pinned' }))
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:25', remote: 'lab', seq: 25, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm25' })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 120))
    assert.equal(a.received.length, 0, 'not delivered to another live session while pinned')
    assert.equal(pinned.received.length, 0)
    assert.equal(bridge.state.workspacePending.length, 1)
    sessions.push({ id: 'session-pinned', cwd: tempWorkspace(home) })
    bridge.pump()
    await waitFor(() => pinned.received.length === 1)
    assert.match(textOf(pinned.received[0].message), /m25/)
    assert.equal(bridge.state.workspacePending.length, 0)
  } finally {
    bridge.stop()
  }
})

test('pin: removing the pin lets routing fall back; session: targets ignore the pin', async () => {
  const home = tmpHome()
  const a = new FakeAgent()
  const b = new FakeAgent()
  const agents = new Map([['session-a', a], ['session-b', b]])
  const sessions = [
    { id: 'session-a', cwd: tempWorkspace(home) },
    { id: 'session-b', cwd: tempWorkspace(home) },
  ]
  fs.writeFileSync(path.join(home, 'session-pins.json'), JSON.stringify({ dense: 'session-b' }))
  const bridge = makeBridge(home, agents, { listSessions: () => sessions })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:26', remote: 'lab', seq: 26, type: 'monitor', project: 'dense',
      target: 'session:session-a', label: 'stall', job: 'm26' })
    bridge.pump()
    await waitFor(() => a.received.length === 1)
    assert.equal(b.received.length, 0, 'explicit session target ignores a pin')
    fs.writeFileSync(path.join(home, 'session-pins.json'), JSON.stringify({}))
    bridge.ingest({ id: 'r:lab:27', remote: 'lab', seq: 27, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm27' })
    bridge.pump()
    await waitFor(() => a.received.length === 2)
    assert.equal(b.received.length, 0, 'after unpin the sticky session (the one that took the '
      + 'explicit session wake) keeps the project route')
    sessions.splice(0, 1)
    agents.delete('session-a')
    bridge.ingest({ id: 'r:lab:28', remote: 'lab', seq: 28, type: 'monitor', project: 'dense',
      target: `workspace:${tempWorkspace(home)}`, label: 'stall', job: 'm28' })
    bridge.pump()
    await waitFor(() => b.received.length === 1)
    assert.equal(bridge.state.routes.dense.session, 'session-b')
  } finally {
    bridge.stop()
  }
})

test('pin guard: a pin in another cwd is refused and held, then delivered once it matches', async () => {
  const home = tmpHome()
  const pinned = new FakeAgent()
  const other = new FakeAgent()
  const agents = new Map([['session-pinned', pinned], ['session-other', other]])
  const workspace = path.join(home, 'DenseAnalysis')
  const sessions = [
    { id: 'session-pinned', cwd: 'D:\\workspace\\OtherProject' },
    { id: 'session-other', cwd: workspace },
  ]
  fs.writeFileSync(path.join(home, 'session-pins.json'),
    JSON.stringify({ dense: 'session-pinned' }))
  const logs = []
  const bridge = makeBridge(home, agents, {
    listSessions: () => sessions, log: (message) => logs.push(message),
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:guard:1', remote: 'lab', seq: 1, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'g1' })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 80))
    assert.equal(pinned.received.length, 0)
    assert.equal(other.received.length, 0, 'a refused pin does not fall back to another session')
    assert.equal(bridge.state.workspacePending.length, 1)
    assert.ok(logs.some((line) => line.includes('pinned to session-pinned refused:')
      && line.includes('does not match project workspace')), `reason logged: ${logs.join(' | ')}`)
    const saved = JSON.parse(fs.readFileSync(path.join(home, 'wakey-plugin-state.json'), 'utf8'))
    assert.deepEqual(saved.liveSessions, sessions)
    assert.deepEqual(saved.workspaces, { dense: workspace })
    assert.equal(saved.pluginPid, process.pid)
    assert.equal(typeof saved.liveSessionsAt, 'number')
    sessions[0].cwd = workspace
    bridge.pump()
    await waitFor(() => pinned.received.length === 1)
    assert.match(textOf(pinned.received[0].message), /g1/)
    assert.equal(other.received.length, 0)
    assert.equal(bridge.state.workspacePending.length, 0)
  } finally {
    bridge.stop()
  }
})

test('pin guard: --force overrides a live cwd mismatch and a not-live pin', async () => {
  const home = tmpHome()
  const pinned = new FakeAgent()
  const other = new FakeAgent()
  const agents = new Map([['session-pinned', pinned], ['session-other', other]])
  const workspace = path.join(home, 'DenseAnalysis')
  const sessions = [{ id: 'session-other', cwd: workspace }]
  fs.writeFileSync(path.join(home, 'session-pins.json'),
    JSON.stringify({ dense: { session: 'session-pinned', force: true } }))
  const logs = []
  const bridge = makeBridge(home, agents, {
    listSessions: () => sessions, log: (message) => logs.push(message),
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:guard:2', remote: 'lab', seq: 2, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'g2' })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 80))
    assert.equal(pinned.received.length, 0)
    assert.equal(other.received.length, 0)
    assert.ok(logs.some((line) => line.includes('forced pin is waiting for the session to become live')))
    sessions.push({ id: 'session-pinned', cwd: 'D:\\workspace\\OtherProject' })
    bridge.pump()
    await waitFor(() => pinned.received.length === 1)
    assert.match(textOf(pinned.received[0].message), /g2/)
    assert.equal(other.received.length, 0)
    assert.ok(logs.some((line) => line.includes('reason=pin (forced)')))
  } finally {
    bridge.stop()
  }
})

test('pin guard: the WakeyWakey workspace session is never pinned for another project, even forced', async () => {
  const home = tmpHome()
  const own = new FakeAgent()
  const agents = new Map([['session-wakey', own]])
  const workspace = path.join(home, 'DenseAnalysis')
  const sessions = [{ id: 'session-wakey', cwd: path.dirname(home) }]
  fs.writeFileSync(path.join(home, 'session-pins.json'),
    JSON.stringify({ dense: { session: 'session-wakey', force: true } }))
  const logs = []
  const bridge = makeBridge(home, agents, {
    listSessions: () => sessions, log: (message) => logs.push(message),
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:guard:3', remote: 'lab', seq: 3, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'g3' })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 80))
    assert.equal(own.received.length, 0)
    assert.equal(bridge.state.workspacePending.length, 1)
    assert.ok(logs.some((line) => line.includes('WakeyWakey session belongs to this workspace; '
      + 'it can never be pinned for another project')), `own-session reason: ${logs.join(' | ')}`)
  } finally {
    bridge.stop()
  }
})

test('session backstop caps wakes even when every job is new', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]),
    { capPerHour: 10, sessionCapPerHour: 2 })
  bridge.start()
  try {
    for (let index = 1; index <= 2; index += 1) {
      appendEvent(home, makeEvent('session-a', `s-${index}`))
      await waitFor(() => agent.received.length === index)
    }
    appendEvent(home, makeEvent('session-a', 's-3'))
    await waitFor(() => agent.received.length === 3)
    assert.match(textOf(agent.received[2].message), /session wake cap reached/)
    appendEvent(home, makeEvent('session-a', 's-4'))
    await new Promise((resolve) => setTimeout(resolve, 200))
    assert.equal(agent.received.length, 3, 'suppressed after the session cap')
  } finally {
    bridge.stop()
  }
})

test('capKey: monitor events split by rule and container', () => {
  assert.equal(capKey({ job: 'm1', rule: 'queue_empty', containers: [] }), 'm1:queue_empty:')
  assert.equal(capKey({ job: 'm1', rule: 'early_error', evidence: { container: 'da_x' } }),
    'm1:early_error:da_x')
  assert.equal(capKey({ job: 'm1', rule: 'container_exited', containers: ['da_x'] }),
    'm1:container_exited:da_x')
  assert.equal(capKey({ job: 'j1', loop_key: 'loop-x' }), 'loop-x')
  assert.equal(capKey({ job: 'j1' }), 'j1')
})

test('monitor events with different rules/containers never share a cap bucket', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]), { capPerHour: 3 })
  bridge.start()
  try {
    const events = [
      makeEvent('session-a', 'm1', { type: 'monitor', rule: 'queue_empty', containers: [],
        evidence: { empty_min: 10 }, digest: 'wakey monitor m1\nqueue_empty' }),
      makeEvent('session-a', 'm1', { type: 'monitor', rule: 'early_error', containers: ['da_x'],
        evidence: { container: 'da_x', pattern: 'Traceback' },
        digest: 'wakey monitor m1\nearly_error' }),
      makeEvent('session-a', 'm1', { type: 'monitor', rule: 'container_exited', containers: ['da_x'],
        evidence: { container: 'da_x', exit_code: 1 }, digest: 'wakey monitor m1\ncontainer_exited' }),
    ]
    for (let index = 0; index < events.length; index += 1) {
      appendEvent(home, events[index])
      await waitFor(() => agent.received.length === index + 1)
    }
    assert.deepEqual(agent.received.map((item) => item.via),
      ['followup', 'followup', 'followup'], 'three separate keys, none capped')
    assert.equal(bridge.state.wakes['m1:queue_empty:'].length, 1)
    assert.equal(bridge.state.wakes['m1:early_error:da_x'].length, 1)
    assert.equal(bridge.state.wakes['m1:container_exited:da_x'].length, 1)
    assert.ok(!bridge.state.capped['m1:early_error:da_x'])
  } finally {
    bridge.stop()
  }
})

test('same monitor, rule and container is capped after capPerHour', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]), { capPerHour: 3 })
  bridge.start()
  try {
    for (let index = 1; index <= 3; index += 1) {
      appendEvent(home, makeEvent('session-a', 'm1', { type: 'monitor', rule: 'early_error',
        containers: ['da_x'], evidence: { container: 'da_x' },
        digest: `wakey monitor m1\nearly_error ${index}` }))
      await waitFor(() => agent.received.length === index)
    }
    appendEvent(home, makeEvent('session-a', 'm1', { type: 'monitor', rule: 'early_error',
      containers: ['da_x'], evidence: { container: 'da_x' },
      digest: 'wakey monitor m1\nearly_error 4' }))
    await waitFor(() => agent.received.length === 4)
    assert.match(textOf(agent.received[3].message), /wake cap reached for m1:early_error:da_x/)
    assert.ok(!textOf(agent.received[3].message).includes('early_error 4'))
  } finally {
    bridge.stop()
  }
})

test('a project wake cap of 6 is enforced per loop key from the event', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]),
    { capPerHour: 3, sessionCapPerHour: 20 })
  bridge.start()
  try {
    for (let index = 1; index <= 7; index += 1) {
      appendEvent(home, makeEvent('session-a', 'm-project', {
        project: 'mock', rule: 'early_error', wake_cap_per_hour: 6,
        containers: ['mock_x'], evidence: { container: 'mock_x' },
        digest: `wakey monitor m-project\nearly_error ${index}`,
      }))
      if (index <= 6) await waitFor(() => agent.received.length === index)
      else await waitFor(() => bridge.state.capped['m-project:early_error:mock_x'] && agent.received.length === 7)
    }
    assert.match(textOf(agent.received[6].message), /wake cap reached for m-project:early_error:mock_x: 6 wakes/)
    assert.ok(!textOf(agent.received[6].message).includes('early_error 7'))
    assert.equal(bridge.state.wakes['m-project:early_error:mock_x'].length, 6)
  } finally {
    bridge.stop()
  }
})

test('a per-key cap of 6 does not hide matrix wakes for distinct jobs', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]),
    { capPerHour: 3, sessionCapPerHour: 20 })
  bridge.start()
  try {
    // The final mock matrix has 15 rows; this is deliberately more than the
    // per-key cap and stays within the per-session backstop.
    for (let index = 1; index <= 15; index += 1) {
      appendEvent(home, makeEvent('session-a', `m${index}`, {
        project: 'mock', rule: 'container_exited', wake_cap_per_hour: 6,
        containers: [`mock_m${index}`],
        evidence: { container: `mock_m${index}`, exit_code: 1 },
        digest: `wakey monitor m${index}\ncontainer_exited`,
      }))
      await waitFor(() => agent.received.length === index)
    }
    assert.equal(bridge.state.sessionWakes['session-a'].length, 15)
    assert.equal(Object.keys(bridge.state.capped).length, 0)
  } finally {
    bridge.stop()
  }
})

// -- daemon heartbeat (phase 3a) --------------------------------------------

function keepalive(daemons) {
  return { type: 'keepalive', last_seq: 12, ts: new Date().toISOString(), daemons }
}

function daemon(extra = {}) {
  return { project: 'dense', mode: 'shadow', shadow: true, poll_s: 60, pid: 404,
    pid_alive: true, started_at: 1796950000, age_s: 10, target: 'session:s1', ...extra }
}

test('a planned stop is an info line, not a daemon_dead wake', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const lines = []
  const bridge = makeBridge(home, new Map([['s1', agent]]),
    { log: (line) => lines.push(line) })
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([
      daemon({ id: 'd-old', started_at: 1796950000, status: 'stopped', age_s: 400,
        pid_alive: false }),
      daemon({ id: 'd-new', started_at: 1796950800, status: 'running', age_s: 20 }),
    ]))
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(agent.received.length, 0)
    const log = lines.join('\n')
    assert.match(log, /daemon dense d-old: planned stop \(status=stopped\)/)
    assert.match(log, /replacement d-new/)
    assert.match(log, /no wake/)
  } finally {
    bridge.stop()
  }
})

test('an incarnation superseded in the same heartbeat never wakes', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const lines = []
  const bridge = makeBridge(home, new Map([['s1', agent]]),
    { log: (line) => lines.push(line) })
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([
      daemon({ id: 'd-old', started_at: 1796950000, age_s: 400 }),
      daemon({ id: 'd-new', started_at: 1796950800, age_s: 20 }),
    ]))
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(agent.received.length, 0)
    const log = lines.join('\n')
    assert.match(log, /superseded in this heartbeat; replacement d-new/)
  } finally {
    bridge.stop()
  }
})

test('a fresh daemon heartbeat sends nothing', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['s1', agent]]))
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 30 })]))
    await new Promise((resolve) => setTimeout(resolve, 120))
    assert.equal(agent.received.length, 0)
    assert.deepEqual(bridge.state.daemonAlerts, {})
  } finally {
    bridge.stop()
  }
})

test('a daemon silent for more than three polls wakes once and re-arms', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['s1', agent]]))
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 200 })]))
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /\[wakey\] daemon_dead dense: no heartbeat for 200s/)
    assert.match(text, /poll 60s/)
    assert.match(text, /mode shadow/)
    // the same episode does not wake twice
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 260 })]))
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(agent.received.length, 1)
    // a fresh tick re-arms, the next silence wakes again
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 5 })]))
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 200 })]))
    await waitFor(() => agent.received.length === 2)
  } finally {
    bridge.stop()
  }
})

test('a daemon heartbeat for another target is never a wake for this session', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['s1', agent]]))
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([daemon({ age_s: 200, target: 'da_orchestrator' })]))
    await new Promise((resolve) => setTimeout(resolve, 120))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.orphans, 0)
  } finally {
    bridge.stop()
  }
})

test('a stale daemon for a workspace with no live session is held and delivered later', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const sessions = []
  const bridge = makeBridge(home, new Map([['session-w', agent]]), {
    listSessions: () => sessions,
  })
  bridge.start()
  try {
    bridge.observeKeepalive('lab', keepalive([daemon({
      age_s: 200, target: `workspace:${tempWorkspace(home)}`,
    })]))
    await new Promise((resolve) => setTimeout(resolve, 120))
    assert.equal(agent.received.length, 0)
    assert.equal(bridge.state.workspacePending.length, 1)
    sessions.push({
      id: 'session-w', cwd: tempWorkspace(home).replace(/\\/g, '/').toLowerCase() + '/',
    })
    bridge._retryWorkspacePending()
    await waitFor(() => agent.received.length === 1)
  } finally {
    bridge.stop()
  }
})

// -- wake policy: hold successes, release on drain / timeout -----------------

let successCounter = 0
function successEvent(session, job, extra = {}) {
  successCounter += 1
  return {
    id: `${job}:${extra.seq ?? successCounter}`,
    seq: extra.seq ?? successCounter,
    ts: new Date().toISOString(),
    job,
    job_name: job,
    session,
    project: 'dense',
    type: 'monitor',
    rule: 'container_exited',
    label: 'completed',
    evidence: { exit_code: 0, status: 'exited' },
    digest: `[wakey] container_exited ${job} exit=0 (completed)`,
    ...extra,
  }
}

test('the built-in wake policy defaults to wake in 30 minutes', () => {
  assert.deepEqual(effectiveWakePolicy(null), { successes: 'wake', maxHoldMs: 30 * 60 * 1000 })
  assert.deepEqual(effectiveWakePolicy({ wake_policy: {} }),
    { successes: 'wake', maxHoldMs: 30 * 60 * 1000 })
})

test('a policy with only max_hold_min keeps the default wake successes', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { max_hold_min: 45 })
  assert.deepEqual(effectiveWakePolicy(JSON.parse(
    fs.readFileSync(path.join(home, 'projects', 'dense.json'), 'utf8'))),
  { successes: 'wake', maxHoldMs: 45 * 60 * 1000 })
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'max-only-job', { seq: 1 }))
    await waitFor(() => agent.received.length === 1)
    assert.match(textOf(agent.received[0].message), /max-only-job/)
    assert.equal(savedHeld(home, 'dense').length, 0)
  } finally {
    bridge.stop()
  }
})

test('without a policy file a completed success wakes immediately', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'default-wake-job', { seq: 1 }))
    await waitFor(() => agent.received.length === 1)
    assert.match(textOf(agent.received[0].message), /default-wake-job/)
    assert.equal(savedHeld(home, 'dense').length, 0)
  } finally {
    bridge.stop()
  }
})

test('explicit successes=hold keeps a completed success held', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'held-job', { seq: 1 }))
    await waitFor(() => savedHeld(home, 'dense').length === 1)
    assert.equal(agent.received.length, 0)
  } finally {
    bridge.stop()
  }
})

test('six held successes release as one wake with six rows when the queue drains', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  const held = () => (bridge.state.held && bridge.state.held.dense) || []
  bridge.start()
  try {
    for (let index = 1; index <= 6; index += 1) {
      appendEvent(home, successEvent('session-a', `job-${index}`, { seq: index }))
    }
    await waitFor(() => held().length === 6)
    assert.equal(agent.received.length, 0)
    appendEvent(home, {
      id: 'drain:7', seq: 7, ts: new Date().toISOString(), job: 'dense', session: 'session-a',
      project: 'dense', type: 'monitor', rule: 'queue_empty', label: 'queue_empty',
      digest: '[wakey] queue_empty: no da_* container for 10 min (watcher drained)',
    })
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /held successes \(6\):/)
    for (let index = 1; index <= 6; index += 1) {
      assert.match(text, new RegExp(`job-${index}#${index}`))
    }
    assert.equal(held().length, 0)
    const journalFile = path.join(home, 'journal', 'job-1.md')
    assert.match(fs.readFileSync(journalFile, 'utf8'), /kind=auto-digest/)
  } finally {
    bridge.stop()
  }
})

test('a failure wake carries the held successes of the same project', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'ok-job', { seq: 1 }))
    appendEvent(home, {
      id: 'fail-job:2', seq: 2, ts: new Date().toISOString(), job: 'fail-job', job_name: 'fail-job',
      session: 'session-a', project: 'dense', type: 'monitor', rule: 'container_exited',
      label: 'exception', evidence: { exit_code: 1, status: 'exited' },
      digest: '[wakey] container_exited fail-job exit=1 [exception]: RuntimeError: boom',
    })
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.match(text, /held successes \(1\):/)
    assert.match(text, /ok-job#1/)
    assert.match(text, /fail-job/)
  } finally {
    bridge.stop()
  }
})

test('held successes release after max_hold_min without a drain', async () => {
  const home = tmpHome()
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', 'dense.json'), JSON.stringify(
    { wake_policy: { successes: 'hold', max_hold_min: 0.002 } }))
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'slow-job', { seq: 1 }))
    await waitFor(() => agent.received.length === 1, 5000)
    const text = textOf(agent.received[0].message)
    assert.match(text, /held successes \(1\):/)
    assert.match(text, /slow-job#1/)
  } finally {
    bridge.stop()
  }
})

test('wake_policy successes=wake delivers at once; a correction always wakes', async () => {
  const home = tmpHome()
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', 'dense.json'), JSON.stringify(
    { wake_policy: { successes: 'wake', max_hold_min: 120 } }))
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'now-job', { seq: 1 }))
    await waitFor(() => agent.received.length === 1)
    // A correction event is a wake-now event even though its label is completed.
    appendEvent(home, successEvent('session-a', 'fix-job', {
      seq: 2, correction: true, evidence: { exit_code: 0, correction_of: 1 },
      digest: '[wakey] container_exited fix-job exit=0 (completed) correction: previously reported unknown',
    }))
    await waitFor(() => agent.received.length === 2)
    assert.match(textOf(agent.received[1].message), /fix-job/)
  } finally {
    bridge.stop()
  }
})

test('a held-release wake writes its job-less project entry into the pending file', async () => {
  const home = tmpHome()
  fs.mkdirSync(path.join(home, 'projects'), { recursive: true })
  fs.writeFileSync(path.join(home, 'projects', 'dense.json'), JSON.stringify(
    { wake_policy: { successes: 'hold', max_hold_min: 0.002 } }))
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, successEvent('session-a', 'slow-job', { seq: 1 }))
    await waitFor(() => agent.received.length === 1, 5000)
    const pending = JSON.parse(fs.readFileSync(
      path.join(home, 'journal', 'pending', 'session-a.json'), 'utf8'))
    const entry = pending.jobs['_project-dense']
    assert.ok(entry, 'the held release is in the pending file')
    assert.equal(entry.jobless, true)
    assert.equal(entry.project, 'dense')
    assert.equal(entry.rule, 'held')
    assert.match(textOf(agent.received[0].message), /held successes \(1\):/)
  } finally {
    bridge.stop()
  }
})

test('a job-less wake text ends with the _project note job', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, makeEvent('session-a', 'dense', {
      seq: 7,
      type: 'monitor',
      rule: 'queue_empty',
      label: 'queue_empty',
      project: 'dense',
      digest: '[wakey] queue_empty: no da_* container for 11 min (watcher drained)',
    }))
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.ok(text.endsWith('call wakey_note with job="_project-dense".'), text)
    assert.doesNotMatch(text, /job="d20261216/)
  } finally {
    bridge.stop()
  }
})

test('a container wake text carries no _project note job', async () => {
  const home = tmpHome()
  const agent = new FakeAgent()
  const bridge = makeBridge(home, new Map([['session-a', agent]]))
  bridge.start()
  try {
    appendEvent(home, makeEvent('session-a', 'title_anchor_wa_smoke', {
      seq: 8,
      type: 'monitor',
      rule: 'container_exited',
      label: 'completed',
      job_name: 'title_anchor_wa_smoke',
      containers: ['da_title_anchor_wa_smoke'],
      project: 'dense',
    }))
    await waitFor(() => agent.received.length === 1)
    const text = textOf(agent.received[0].message)
    assert.ok(text.endsWith('After handling this, call wakey_note once per job with result, '
      + 'decision and next step.'), text)
    assert.doesNotMatch(text, /_project-/)
  } finally {
    bridge.stop()
  }
})

test('redelivery to another session never releases held successes or moves the project route', async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const owner = new FakeAgent()
  const other = new FakeAgent()
  const workspace = path.join(home, 'DenseAnalysis')
  const sessions = [{ id: 'session-owner', cwd: workspace }, { id: 'session-other', cwd: workspace }]
  fs.writeFileSync(path.join(home, 'session-pins.json'), JSON.stringify({ dense: 'session-owner' }))
  const bridge = makeBridge(home, new Map([['session-owner', owner], ['session-other', other]]), {
    listSessions: () => sessions,
  })
  bridge.state.workspaces = { dense: workspace }
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:900', remote: 'lab', seq: 900, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'stall-1' })
    bridge.pump()
    await waitFor(() => owner.received.length === 1)
    assert.equal(bridge.state.routes.dense.session, 'session-owner')
    appendEvent(home, successEvent('session-owner', 'azs_recompute', { seq: 901 }))
    await waitFor(() => savedHeld(home, 'dense').length === 1)
    appendEvent(home, makeEvent('session-other', 'azs_recompute', {
      seq: 902, project: 'dense', type: 'monitor', rule: 'redeliver', label: 'redelivered',
      digest: 'redelivered #502', redelivered_seqs: [501],
    }))
    await waitFor(() => other.received.length === 1)
    assert.equal(savedHeld(home, 'dense').length, 1, 'the success must still be held')
    assert.equal(owner.received.length, 1)
    assert.equal(bridge.state.routes.dense.session, 'session-owner')
    bridge.ingest({ id: 'r:lab:903', remote: 'lab', seq: 903, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, rule: 'queue_empty', label: 'queue_empty',
      job: 'dense', digest: 'queue drained' })
    bridge.pump()
    await waitFor(() => owner.received.length === 2)
    assert.match(textOf(owner.received[1].message), /held successes \(1\):/)
    assert.match(textOf(owner.received[1].message), /azs_recompute/)
  } finally {
    bridge.stop()
  }
})

test('the canonical registration wins over a stale pin and workspace copy', async () => {
  const home = tmpHome()
  const old = new FakeAgent()
  const current = new FakeAgent()
  const workspace = path.join(home, 'workspace')
  fs.mkdirSync(path.join(workspace, '.wakey'), { recursive: true })
  fs.writeFileSync(path.join(home, 'session-pins.json'), JSON.stringify({ dense: 'session-a' }))
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    dense: { workspace, session: 'session-b' },
  }))
  fs.writeFileSync(path.join(workspace, '.wakey', 'session.json'), JSON.stringify({
    project: 'dense', session: 'session-a', workspace,
  }))
  const bridge = makeBridge(home, new Map([['session-a', old], ['session-b', current]]), {
    listSessions: () => [{ id: 'session-b', cwd: workspace }],
  })
  bridge.start()
  try {
    bridge.ingest({ id: 'r:lab:911', remote: 'lab', seq: 911, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'm1' })
    bridge.pump()
    await waitFor(() => current.received.length === 1)
    assert.match(textOf(current.received[0].message), /^\[wakey\].*to: session-b\n\n/s)
    assert.equal(old.received.length, 0)
  } finally {
    bridge.stop()
  }
})

test('registration churn sends the retired session only its replacement notice', async () => {
  const home = tmpHome()
  const old = new FakeAgent()
  const current = new FakeAgent()
  const workspace = path.join(home, 'workspace')
  fs.mkdirSync(path.join(workspace, '.wakey'), { recursive: true })
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    dense: { workspace, session: 'session-new' },
  }))
  fs.writeFileSync(path.join(workspace, '.wakey', 'session.json'), JSON.stringify({
    project: 'dense', session: 'session-new', workspace,
  }))
  const bridge = makeBridge(home, new Map([['session-old', old], ['session-new', current]]), {
    listSessions: () => [{ id: 'session-old', cwd: workspace }, { id: 'session-new', cwd: workspace }],
  })
  bridge.start()
  try {
    appendEvent(home, makeEvent('session-old', 'session', {
      seq: 921, project: 'dense', type: 'monitor', rule: 'session_replaced',
      label: 'session_replaced', target: 'session:session-old',
      digest: 'replaced by session-new; stop receiving project wakes',
    }))
    await waitFor(() => old.received.length === 1)
    assert.match(textOf(old.received[0].message), /to: session-old/)
    bridge.ingest({ id: 'r:lab:922', remote: 'lab', seq: 922, type: 'monitor', project: 'dense',
      target: `workspace:${workspace}`, label: 'stall', job: 'm2' })
    bridge.pump()
    await waitFor(() => current.received.length === 1)
    assert.equal(old.received.length, 1, 'the reopened/retired session receives no project wake')
    assert.match(textOf(current.received[0].message), /to: session-new/)
    assert.equal(bridge.state.routes.dense.session, 'session-new')
  } finally {
    bridge.stop()
  }
})

test('an offline retired session notice is logged and dropped, while job wakes stay strict', async () => {
  const home = tmpHome()
  const workspace = path.join(home, 'mock')
  fs.mkdirSync(workspace)
  const current = new FakeAgent()
  const live = [{ id: 'session-new', cwd: workspace }]
  const logs = []
  const notices = []
  const bridge = makeBridge(home, new Map([['session-new', current]]), {
    listSessions: () => live,
    log: (line) => logs.push(line),
    notify: (note) => notices.push(note),
  })
  bridge.start()
  try {
    bridge.ingest({
      id: 'session:35', seq: 35, ts: '2026-12-30T10:43:45+09:00',
      remote: 'lab', project: 'mock', job: 'session', type: 'monitor',
      rule: 'session_replaced', label: 'session_replaced',
      session: 'session-old', target: 'session:session-old',
      digest: 'session-old was replaced by session-new',
    })
    bridge.pump()
    await new Promise((resolve) => setTimeout(resolve, 100))
    assert.equal((bridge.state.pending['session-old'] || []).length, 0)
    assert.equal(bridge.state.workspacePending.length, 0)
    assert.equal(bridge.state.undeliverable.length, 0)
    assert.equal(bridge.state.delivered.includes('session:35'), false)
    assert.equal(current.received.length, 0)
    assert.deepEqual(notices, [])
    assert.ok(logs.some((line) => /session_replaced dropped \(best effort\): id=session:35/.test(line)
      && /retired session=session-old is not live/.test(line)))

    // Only session_replaced is best effort. A real job wake for an offline
    // session is still kept pending instead of being silently discarded.
    bridge.ingest({
      id: 'mock:job:36', seq: 36, ts: new Date().toISOString(), remote: 'lab',
      project: 'mock', job: 'trace_job', job_name: 'trace_job', type: 'monitor',
      rule: 'progress_check', label: 'progress_check', session: 'session-old',
      target: 'session:session-old', digest: '[wakey] progress_check trace_job',
    })
    bridge.pump()
    assert.deepEqual((bridge.state.pending['session-old'] || []).map((event) => event.id),
      ['mock:job:36'])
    assert.equal(bridge.state.undeliverable.length, 0)
  } finally {
    bridge.stop()
  }
})

test('a persisted offline session_replaced notice is cleared on restart without an alert', () => {
  const home = tmpHome()
  const workspace = path.join(home, 'mock')
  fs.mkdirSync(workspace)
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    mock: { session: 'session-new', workspace },
  }))
  const notice = {
    id: 'session:35', seq: 35, ts: '2026-12-30T10:43:45+09:00',
    project: 'mock', job: 'session', type: 'monitor', rule: 'session_replaced',
    label: 'session_replaced', session: 'session-old',
    target: 'session:session-old', digest: 'session-old was replaced by session-new',
  }
  fs.writeFileSync(path.join(home, 'wakey-plugin-state.json'), JSON.stringify({
    pending: { 'session-old': [notice] },
    undeliverable: [{ ...notice, reason: 'legacy courtesy notice' }],
    workspacePending: [notice],
    held: { mock: [notice] },
    delivered: [],
  }))
  const logs = []
  const notices = []
  const bridge = makeBridge(home, new Map([['session-new', new FakeAgent()]]), {
    listSessions: () => [{ id: 'session-new', cwd: workspace }],
    log: (line) => logs.push(line),
    notify: (note) => notices.push(note),
  })
  bridge.start()
  try {
    assert.deepEqual(bridge.state.pending, {})
    assert.deepEqual(bridge.state.workspacePending, [])
    assert.deepEqual(bridge.state.undeliverable, [])
    assert.deepEqual(bridge.state.held, { mock: [] })
    assert.deepEqual(notices, [])
    assert.ok(logs.some((line) => /session_replaced dropped \(best effort\): id=session:35/.test(line)
      && /retired session=session-old is not live \[pending\]/.test(line)))
    const saved = JSON.parse(fs.readFileSync(path.join(home, 'wakey-plugin-state.json'), 'utf8'))
    assert.deepEqual(saved.pending, {})
    assert.deepEqual(saved.undeliverable, [])
    assert.deepEqual(saved.workspacePending, [])
    assert.deepEqual(saved.held.mock, [])
  } finally {
    bridge.stop()
  }
})

test('real CLI register and pin share one route: B gets the next wake and held successes, then pin returns to A', {
  skip: e2eSkip,
}, async () => {
  const home = tmpHome()
  writePolicy(home, 'dense', { successes: 'hold' })
  const workspace = path.join(home, 'DenseAnalysis')
  const oldId = 'session-old'
  const newId = 'session-new'
  const sessions = [
    { id: oldId, cwd: workspace },
    { id: newId, cwd: workspace },
  ]
  fs.mkdirSync(workspace, { recursive: true })
  fs.writeFileSync(path.join(workspace, 'wakey.project.json'), JSON.stringify({
    version: 2, project: 'dense', repo: workspace, remote: 'lab',
    target: `workspace:${workspace}`, data_root: '/data/michael',
    workdir: '/data/DenseAnalysis', container: { prefix: 'dense_' },
    mounts: { ro: ['/data/michael/DenseAnalysis:/data/DenseAnalysis'] },
    gpus: { allowed: [] }, images: { allow: ['9fc6ed1139f3'] },
  }))
  fs.writeFileSync(path.join(home, 'wakey-plugin-state.json'), JSON.stringify({
    liveSessions: sessions,
    liveSessionsAt: Date.now(),
    pluginPid: process.pid,
    knownSessions: { [oldId]: workspace, [newId]: workspace },
    workspaces: { dense: workspace },
  }))
  const record = () => JSON.parse(fs.readFileSync(path.join(home, 'registrations.json'), 'utf8')).dense
  const pins = () => JSON.parse(fs.readFileSync(path.join(home, 'session-pins.json'), 'utf8'))
  const copy = () => JSON.parse(fs.readFileSync(
    path.join(workspace, '.wakey', 'session.json'), 'utf8'))

  assert.match(runWakeyCli(home, oldId, ['register', '--project', 'dense'], workspace),
    /registered dense -> session-old/)
  assert.equal(record().session, oldId)
  assert.equal(pins().dense, oldId)
  assert.equal(copy().session, oldId)

  const old = new FakeAgent()
  const current = new FakeAgent()
  const bridge = makeBridge(home, new Map([[oldId, old], [newId, current]]), {
    listSessions: () => sessions,
  })
  bridge.start()
  try {
    // A completed job is held for A while A is the registered owner.
    appendEvent(home, successEvent(oldId, 'held-a', { seq: 1001 }))
    await waitFor(() => savedHeld(home, 'dense').length === 1)
    assert.equal(old.received.length, 0)

    // A real CLI registration by B replaces A in every compatibility view.
    assert.match(runWakeyCli(home, newId, ['register', '--project', 'dense'], workspace),
      /registered dense -> session-new/)
    assert.equal(record().session, newId)
    assert.equal(record().source, 'register')
    assert.equal(pins().dense, newId)
    assert.equal(copy().session, newId)
    assert.match(runWakeyCli(home, newId, ['pin', '--list']), /dense: session-new/)

    // The replacement notice reaches retired A exactly once; no project wake does.
    await waitFor(() => old.received.length === 1)
    assert.match(textOf(old.received[0].message), /to: session-old/)
    assert.match(textOf(old.received[0].message), /session_replaced/)
    assert.equal(savedHeld(home, 'dense').length, 1, 'churn does not release held successes')

    // The next project wake and the held success both go to B.
    bridge.ingest({
      id: 'next-for-b:1002', seq: 1002, ts: new Date().toISOString(), job: 'next-for-b',
      project: 'dense', type: 'monitor', rule: 'container_exited',
      target: `workspace:${workspace}`, status: 'failed',
      label: 'oom', digest: '[wakey] container_exited da_next_for_b exit=1 [oom]: out of memory',
    })
    bridge.pump()
    await waitFor(() => current.received.length === 1)
    const toB = textOf(current.received[0].message)
    assert.match(toB, /to: session-new/)
    assert.match(toB, /next-for-b/)
    assert.match(toB, /held successes \(1\):/)
    assert.match(toB, /held-a#1001/)
    assert.equal(old.received.length, 1, 'A got only its one retirement message')
    assert.equal(savedHeld(home, 'dense').length, 0)

    // A manual pin back to A changes the registration record and all mirrors.
    assert.match(runWakeyCli(home, newId, ['pin', 'dense', oldId]),
      /pinned dense -> session-old/)
    assert.equal(record().session, oldId)
    assert.equal(record().source, 'pin')
    assert.equal(pins().dense, oldId)
    assert.equal(copy().session, oldId)
    assert.match(runWakeyCli(home, newId, ['pin', '--list']), /dense: session-old/)

    bridge.ingest({
      id: 'back-to-a:1003', seq: 1003, ts: new Date().toISOString(), job: 'back-to-a',
      project: 'dense', type: 'monitor', rule: 'container_exited',
      target: `workspace:${workspace}`, status: 'failed',
      label: 'oom', digest: '[wakey] container_exited da_back_to_a exit=1 [oom]: out of memory',
    })
    bridge.pump()
    await waitFor(() => old.received.length === 2)
    assert.match(textOf(old.received[1].message), /to: session-old/)
    assert.match(textOf(old.received[1].message), /back-to-a/)
    assert.equal(current.received.length, 1)
    assert.equal(bridge.state.routes.dense.session, oldId)
  } finally {
    bridge.stop()
  }
})
