/**
 * One real DSH-side bridge process for the multi-host integration test.
 *
 * It owns one fake agent/session and uses the real WakeyBridge and
 * RemoteStreams election. The transport is an in-memory EventEmitter fed by
 * the parent over IPC; no lab host, ssh or job is involved.
 */
import fs from 'node:fs'
import path from 'node:path'
import { EventEmitter } from 'node:events'

import { WakeyBridge } from '../../wakey-bridge.js'
import { RemoteStreams } from '../../remotes.js'

const options = JSON.parse(process.argv[2])
const { home, hostId, sessionId, cwd, workspaceA } = options
const logPath = path.join(home, 'fake-remote-events.jsonl')

class FakeAgent {
  constructor() {
    this.status = 'idle'
    this.received = []
    this.session = { id: sessionId, cwd }
  }
  followup(message) { this.received.push(message) }
  steer(message) { this.received.push(message) }
}

class FakeChild extends EventEmitter {
  constructor(after) {
    super()
    this.stdout = new EventEmitter()
    this.stderr = new EventEmitter()
    this.killed = false
    this.after = after
  }
  kill() {
    if (this.killed) return
    this.killed = true
    setImmediate(() => this.emit('exit', 0, null))
  }
}

const agent = new FakeAgent()
let transport = null
const spawn = (command, args) => {
  const at = args.indexOf('--after')
  const after = at >= 0 ? Number(args[at + 1]) || 0 : 0
  const child = new FakeChild(after)
  transport = child
  // A real ssh stream starts at the cursor's server log. Replay anything past
  // it: this is what makes a takeover lossless when the old owner died with
  // bytes still unacknowledged.
  setImmediate(() => {
    if (child.killed) return
    let text = ''
    try { text = fs.readFileSync(logPath, 'utf8') } catch { /* first start */ }
    for (const line of text.split('\n')) {
      if (!line.trim()) continue
      const event = JSON.parse(line)
      if (Number(event.seq) > after) child.stdout.emit('data', Buffer.from(`${line}\n`))
    }
  })
  return child
}

const bridge = new WakeyBridge({
  home,
  hostId,
  getAgent: (id) => (id === sessionId ? agent : undefined),
  listSessions: () => [{ id: sessionId, cwd }],
  makeMessage: ({ text, session }) => ({ role: 'user', session, text }),
  pollMs: 15,
  coalesceSeconds: 0,
  hostStaleMs: 2_000,
  log: () => {},
  now: () => Date.now(),
})
const streams = new RemoteStreams({
  home,
  hostId,
  onEvent: (event) => bridge.ingest(event),
  onKeepalive: (remote, event) => bridge.observeKeepalive(remote, event),
  onDelivered: (batch) => streams.acknowledge(batch),
  remotes: {
    lab: { ssh: 'lab', dir: '/data/michael/wakeywakey/mock', home: '/data/michael/wakeywakey/mock/state',
      pyz: '/data/michael/wakeywakey/mock/wakey.pyz', python: 'python3' },
  },
  spawn,
  clientHost: osName(),
  leaseTtlMs: 400,
  electionMs: 30,
  keepaliveSeconds: 1,
  log: () => {},
  now: () => Date.now(),
})
function osName() { return 'wakey-test-laptop' }

bridge.onDelivered = (batch) => streams.acknowledge(batch)
bridge.start()
streams.start()

process.on('message', (message) => {
  if (message.cmd === 'emit') {
    if (!streams.owner || !transport || transport.killed) {
      process.send({ reply: message.id, ok: false, owner: streams.owner })
      return
    }
    transport.stdout.emit('data', Buffer.from(`${message.line}\n`))
    process.send({ reply: message.id, ok: true, owner: streams.owner })
    return
  }
  if (message.cmd === 'status') {
    process.send({
      reply: message.id,
      owner: streams.owner,
      children: streams.children.size,
      pid: process.pid,
      cursor: streams.cursorOf('lab'),
      live: bridge.state.liveSessions,
      messages: agent.received.map((item) => item.text),
      delivered: [...bridge.state.delivered],
      leaseHealth: streams.health(),
    })
  }
})

const shutdown = () => {
  streams.stop()
  bridge.stop()
  process.exit(0)
}
process.on('SIGTERM', shutdown)
process.on('SIGINT', shutdown)
