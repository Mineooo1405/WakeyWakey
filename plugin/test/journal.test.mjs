// Journal on the plugin side: format parity, auto entries, replacement by a note,
// shared notes for a coalesced wake, and the interrupted-turn "no reply" case.
import './workspace-guard.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { JOURNAL_INSTRUCTION, WakeyBridge } from '../wakey-bridge.js'
import {
  JOB_CAP, appendEntry, autoEntry, copyNote, hasNote, isoAt, journalDir, jobPath, lastAssistantText,
  notesFor, readPending, redact, safeJob, writePending,
} from '../journal.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))

function tmpHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-journal-'))
}

function makeEvent(session, job, extra = {}) {
  return {
    id: `${job}:${extra.seq ?? 1}`,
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
  constructor(status = 'idle', replies = []) {
    this.status = status
    this.received = []
    this.session = {
      deriveMessages: () => replies.map((text) => ({ role: 'assistant', content: [{ type: 'text', text }] })),
    }
  }
  followup(message) { this.received.push(message) }
  steer(message) { this.received.push(message) }
}

function makeBridge(home, agents, overrides = {}) {
  return new WakeyBridge({
    home,
    getAgent: (session) => agents.get(session),
    pollMs: 10,
    coalesceSeconds: 0.02,
    journalSweepMs: 1000,
    ...overrides,
  })
}

function makeClock() {
  const state = { now: Date.now() }
  return {
    now: () => state.now,
    advance: (ms) => { state.now += ms },
  }
}

async function waitFor(check, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (check()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error('timed out waiting for condition')
}

test('redaction matches the shared fixture', () => {
  const fixture = JSON.parse(fs.readFileSync(path.join(HERE, 'fixtures', 'redact_samples.json'), 'utf8'))
  for (const sample of fixture.samples) assert.equal(redact(sample.text), sample.expected, sample.text)
})

test('safeJob refuses traversal and spaces', () => {
  for (const bad of ['../etc', 'a b', '', '..', 'x/y']) assert.throws(() => safeJob(bad))
  assert.equal(safeJob('e_both_s0'), 'e_both_s0')
})

test('an auto entry is replaced by the real note for the same seq', () => {
  const home = tmpHome()
  autoEntry({ home, job: 'e_both_s0', seq: 7, rule: 'container_exited', text: 'auto text' })
  const row = appendEntry({ home, job: 'e_both_s0', seq: 7, kind: 'note', text: 'real note' })
  assert.equal(row.replaced, true)
  const text = fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8')
  assert.equal(text.split('## ').length - 1, 1)
  assert.match(text, /kind=note/)
  assert.doesNotMatch(text, /kind=auto/)
  assert.equal(hasNote(home, 'e_both_s0', [7]), true)
  assert.deepEqual(notesFor(home, 'e_both_s0', [7]), ['real note'])
})

test('the job file rotates at its cap', () => {
  const home = tmpHome()
  // the auto text is capped at MAX_AUTO, so rotation needs enough entries to pass JOB_CAP
  for (let seq = 1; seq <= Math.ceil(JOB_CAP / 1800) + 2; seq += 1) {
    appendEntry({ home, job: 'e_both_s0', seq, kind: 'auto', text: `${seq} ` + 'y'.repeat(1800) })
  }
  assert.ok(fs.existsSync(path.join(journalDir(home), 'e_both_s0.md')))
  assert.ok(fs.existsSync(path.join(journalDir(home), 'e_both_s0.2.md')))
})

test('lastAssistantText reads the last settled assistant text', () => {
  const agent = new FakeAgent('idle', ['first', 'second'])
  assert.equal(lastAssistantText(agent), 'second')
  assert.equal(lastAssistantText(new FakeAgent('idle', [])), '')
  assert.equal(lastAssistantText({}), '')
})

test('the wake prompt tells the turn to write a note', async () => {
  const home = tmpHome()
  const agents = new Map([['session-a', new FakeAgent('busy')]])
  const bridge = makeBridge(home, agents)
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 1 }))
  bridge.pump()
  await waitFor(() => agents.get('session-a').received.length > 0)
  const text = agents.get('session-a').received[0].content.map((part) => part.text).join('\n')
  assert.ok(text.includes(JOURNAL_INSTRUCTION))
  assert.ok(text.includes('[wakey]'))
})

test('a turn that ends without a note gets an auto entry', async () => {
  const home = tmpHome()
  const agent = new FakeAgent('busy', ['handled it, rerun queued'])
  const agents = new Map([['session-a', agent]])
  const clock = makeClock()
  const bridge = makeBridge(home, agents, { now: clock.now })
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 3 }))
  bridge.pump()
  await waitFor(() => agent.received.length > 0)
  const pending = readPending({ home, session: 'session-a' })
  assert.equal(pending.jobs.e_both_s0.seq, 3)
  agent.status = 'idle'
  clock.advance(30_000)
  bridge.lastJournalSweep = 0
  bridge.pump()
  const text = fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8')
  assert.match(text, /kind=auto/)
  assert.match(text, /rerun queued/)
  assert.equal(bridge.state.journalPending.length, 0)
})

test('a turn with no reply writes kind=none', async () => {
  const home = tmpHome()
  const agent = new FakeAgent('busy', [])
  const agents = new Map([['session-a', agent]])
  const clock = makeClock()
  const bridge = makeBridge(home, agents, { now: clock.now })
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 4 }))
  bridge.pump()
  await waitFor(() => agent.received.length > 0)
  agent.status = 'idle'
  clock.advance(30_000)
  bridge.lastJournalSweep = 0
  bridge.pump()
  assert.match(fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8'), /kind=none/)
})

test('a steered wake is marked, and the note keeps the mark', async () => {
  const home = tmpHome()
  const agent = new FakeAgent('busy', ['steered reply'])
  const agents = new Map([['session-a', agent]])
  const clock = makeClock()
  const bridge = makeBridge(home, agents, { now: clock.now })
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 5 }))
  bridge.pump()
  await waitFor(() => agent.received.length > 0)
  agent.status = 'idle'
  clock.advance(30_000)
  bridge.lastJournalSweep = 0
  bridge.pump()
  assert.match(fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8'), /kind=auto-steer/)
  const row = appendEntry({ home, job: 'e_both_s0', seq: 5, kind: 'note-steer', text: 'decided' })
  assert.equal(row.replaced, true)
  assert.match(fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8'), /kind=note-steer/)
})

test('a coalesced wake copies the one note it got to the other jobs', async () => {
  const home = tmpHome()
  const agent = new FakeAgent('busy', ['one reply for the batch'])
  const agents = new Map([['session-a', agent]])
  const clock = makeClock()
  const bridge = makeBridge(home, agents, { now: clock.now })
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 6 }))
  bridge.ingest(makeEvent('session-a', 'e_both_s1', { seq: 7 }))
  bridge.pump()
  await waitFor(() => agent.received.length > 0)
  appendEntry({ home, job: 'e_both_s0', seq: 6, kind: 'note', text: 'shared decision' })
  agent.status = 'idle'
  clock.advance(30_000)
  bridge.lastJournalSweep = 0
  bridge.pump()
  const copied = fs.readFileSync(jobPath(home, 'e_both_s1'), 'utf8')
  assert.match(copied, /kind=note-copy/)
  assert.match(copied, /shared decision/)
})

test('a second wake inside the grace window does not cancel the first auto entry', async () => {
  const home = tmpHome()
  const agent = new FakeAgent('busy', ['handled the first', 'handled the second'])
  const agents = new Map([['session-a', agent]])
  const clock = makeClock()
  const bridge = makeBridge(home, agents, { now: clock.now })
  bridge.ingest(makeEvent('session-a', 'e_both_s0', { seq: 10 }))
  bridge.pump()
  await waitFor(() => agent.received.length === 1)
  clock.advance(2_000)
  agent.status = 'idle'
  bridge.ingest(makeEvent('session-a', 'e_both_s1', { seq: 11 }))
  agent.status = 'busy'
  bridge.pump()
  await waitFor(() => agent.received.length === 2)
  assert.equal(bridge.state.journalPending.length, 2)
  agent.status = 'idle'
  clock.advance(30_000)
  bridge.lastJournalSweep = 0
  bridge.pump()
  assert.match(fs.readFileSync(jobPath(home, 'e_both_s0'), 'utf8'), /kind=auto/)
  assert.match(fs.readFileSync(jobPath(home, 'e_both_s1'), 'utf8'), /kind=auto/)
  assert.equal(bridge.state.journalPending.length, 0)
})

test('writePending and copyNote keep the shared format', () => {
  const home = tmpHome()
  writePending({ home, session: 'session-a', jobs: { e_both_s0: { seq: 9, rule: 'r', label: 'l' } }, steered: true, now: 1797000000000 })
  const pending = readPending({ home, session: 'session-a' })
  assert.equal(pending.steered, true)
  assert.equal(pending.jobs.e_both_s0.seq, 9)
  const row = copyNote({ home, job: 'e_both_s0', seq: 9, text: 'copied', now: 1797000000000 })
  assert.equal(row.kind, 'note-copy')
  assert.equal(isoAt(0), '1970-01-01T00:00:00Z')
  assert.match(isoAt(1797000000000), /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/)
})

test('a later wake merges into the pending file instead of dropping earlier jobs', () => {
  const home = tmpHome()
  writePending({ home, session: 'session-a', now: 1797000000000,
    jobs: { q256_s1: { seq: 130, rule: 'container_exited', label: 'completed' } } })
  writePending({ home, session: 'session-a', now: 1797000100000,
    jobs: { d20261214: { seq: 131, rule: 'queue_empty', label: 'queue_empty',
      jobless: true, project: 'dense' } } })
  const pending = readPending({ home, session: 'session-a' })
  assert.deepEqual(Object.keys(pending.jobs).sort(), ['d20261214', 'q256_s1'])
  assert.equal(pending.jobs.q256_s1.seq, 130)
  assert.equal(pending.jobs.d20261214.jobless, true)
  assert.equal(pending.jobs.d20261214.project, 'dense')
  assert.equal(pending.at, 1797000100000)
})

test('the pending file keeps the newest seq and stays bounded', () => {
  const home = tmpHome()
  writePending({ home, session: 'session-b',
    jobs: { e_both_s0: { seq: 7, rule: 'r', label: 'l' } }, now: 1797000000000 })
  writePending({ home, session: 'session-b',
    jobs: { e_both_s0: { seq: 3, rule: 'r', label: 'l' } }, now: 1797000000000 })
  assert.equal(readPending({ home, session: 'session-b' }).jobs.e_both_s0.seq, 7)
  const many = {}
  for (let index = 0; index < 210; index += 1) many[`job_${index}`] = { seq: index, rule: 'r', label: 'l' }
  writePending({ home, session: 'session-c', jobs: many, now: 1797000000000 })
  const kept = Object.keys(readPending({ home, session: 'session-c' }).jobs)
  assert.equal(kept.length, 200)
  assert.ok(kept.includes('job_209') && !kept.includes('job_0'))
})
