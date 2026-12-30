// Run the real WakeyBridge against a real events.jsonl and a fake DSH session.
//
// Python's end-to-end test produces the stream with real daemon/monitor code.
// This helper only supplies the DSH host boundary: one live session object
// with followup/steer that records the delivered user messages. It exits with
// JSON evidence, so the Python test can assert what actually arrived.

import fs from 'node:fs'
import path from 'node:path'
import { WakeyBridge } from '../../wakey-bridge.js'

const [homeArg, workspaceArg, session] = process.argv.slice(2)
if (!homeArg || !workspaceArg || !session) {
  console.error('usage: node e2e-fake-session.mjs <home> <workspace> <session>')
  process.exit(2)
}
const home = path.resolve(homeArg)
const workspace = path.resolve(workspaceArg)
const streamPath = path.join(home, 'events.jsonl')
const expected = fs.readFileSync(streamPath, 'utf8').split(/\r?\n/)
  .filter((line) => line.trim()).map((line) => JSON.parse(line))
const expectedIds = expected.map((event) => event.id)

const agent = {
  status: 'idle',
  received: [],
  followup(message) { this.received.push({ via: 'followup', message }) },
  steer(message) { this.received.push({ via: 'steer', message }) },
}
const agents = new Map([[session, agent]])
const sessions = [{ id: session, cwd: workspace }]
const deliveredBatches = []
const logs = []
const bridge = new WakeyBridge({
  home,
  getAgent: (id) => agents.get(id),
  listSessions: () => sessions,
  pollMs: 10,
  coalesceSeconds: 0.03,
  capPerHour: 1000,
  sessionCapPerHour: 1000,
  journalEnabled: false,
  log: (line) => logs.push(String(line)),
})
const realAck = bridge._ack.bind(bridge)
bridge._ack = (target, batch, composed) => {
  // Observe only after the real transport accepted the message. The real
  // _ack below still performs all state updates and journal work.
  deliveredBatches.push({
    session: target,
    ids: batch.map((event) => event.id),
    text: composed.text,
  })
  return realAck(target, batch, composed)
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const pendingCount = () => Object.values(bridge.state.pending || {})
  .reduce((count, rows) => count + (Array.isArray(rows) ? rows.length : 0), 0)
const workspacePendingCount = () => (bridge.state.workspacePending || []).length
const ackedIds = () => new Set(deliveredBatches.flatMap((batch) => batch.ids))
const done = () => {
  const acked = ackedIds()
  return expectedIds.every((id) => acked.has(id)) && pendingCount() === 0
    && workspacePendingCount() === 0
}

let timedOut = false
try {
  bridge.start()
  const deadline = Date.now() + 20_000
  while (Date.now() < deadline && !done()) await sleep(20)
  if (!done()) timedOut = true
  // A late duplicate would otherwise race this evidence collection.
  await sleep(400)
} finally {
  bridge.stop()
}

const textOf = (message) => (message && Array.isArray(message.content)
  ? message.content.map((part) => part.text || '').join('\n') : '')
console.log(JSON.stringify({
  timedOut,
  expectedIds,
  batches: deliveredBatches,
  messages: agent.received.map((row) => ({ via: row.via, text: textOf(row.message) })),
  logs,
  state: {
    delivered: bridge.state.delivered,
    pending: bridge.state.pending,
    workspacePending: bridge.state.workspacePending,
    undeliverable: bridge.state.undeliverable,
    orphans: bridge.state.orphans,
    noId: bridge.state.noId,
  },
}))
