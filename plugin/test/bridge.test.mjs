import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { MESSAGE_HEADER, WakeyBridge } from '../wakey-bridge.js'

function tmpHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-dsh-'))
}

function appendEvent(home, event) {
  fs.appendFileSync(path.join(home, 'events.jsonl'), JSON.stringify(event) + '\n')
}

let counter = 0
function makeEvent(session, job, extra = {}) {
  counter += 1
  return {
    id: `${job}:finished:${Date.now()}-${counter}`,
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
