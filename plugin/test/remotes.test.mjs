/**
 * Remote stream plumbing, against a fake ssh spawn and a fake clock.
 * No dsh imports: this is the dsh-free half, like wakey-bridge.
 */
import './workspace-guard.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { EventEmitter } from 'node:events'

import {
  RemoteStreams, streamArgv, streamCommand, CONNECT_TIMEOUT_S,
} from '../remotes.js'
import { WakeyBridge } from '../wakey-bridge.js'

const tmpRoot = path.join(process.cwd(), '.tmp')

function workdir() {
  fs.mkdirSync(tmpRoot, { recursive: true })
  return fs.mkdtempSync(path.join(tmpRoot, 'remotes-test-'))
}

class FakeChild extends EventEmitter {
  constructor() {
    super()
    this.stdout = new EventEmitter()
    this.stderr = new EventEmitter()
    this.killed = false
  }
  kill() {
    this.killed = true
  }
}

function fakeSpawn() {
  const children = []
  const spawn = (cmd, args, opts) => {
    const child = new FakeChild()
    child.cmd = cmd
    child.args = args
    child.opts = opts
    children.push(child)
    return child
  }
  return { spawn, children }
}

function fakeClock() {
  const timers = []
  let now = 0
  return {
    timers,
    now: () => now,
    setTimer: (fn, ms) => {
      const timer = { fn, ms, at: now + ms, fired: false, cleared: false }
      timers.push(timer)
      return timer
    },
    clearTimer: (timer) => {
      if (timer) timer.cleared = true
    },
    advance(ms) {
      now += ms
      for (const timer of timers) {
        if (!timer.fired && !timer.cleared && timer.at <= now) {
          timer.fired = true
          timer.fn()
        }
      }
    },
  }
}

function remoteRecord(overrides = {}) {
  return {
    name: 'lab', ssh: 'lab', port: null,
    dir: '/data/michael/wakeywakey',
    pyz: '/data/michael/wakeywakey/wakey.pyz',
    home: '/data/michael/wakeywakey/state',
    python: 'python3',
    ...overrides,
  }
}

function makeStreams(remotes, overrides = {}) {
  const dir = workdir()
  const clock = fakeClock()
  const { spawn, children } = fakeSpawn()
  const events = []
  const delivered = []
  const logs = []
  const streams = new RemoteStreams({
    home: dir,
    remotes,
    onEvent: (event) => events.push(event),
    onDelivered: (batch) => delivered.push(batch),
    spawn,
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    log: (message) => logs.push(message),
    random: () => 0.5,
    ...overrides,
  })
  return { streams, dir, clock, children, events, delivered, logs }
}

test('streamArgv carries ssh options, port and the remote command', () => {
  const argv = streamArgv(remoteRecord({ port: 2222 }), 12)
  assert.equal(argv[0], 'ssh')
  assert.ok(argv.includes(`ConnectTimeout=${CONNECT_TIMEOUT_S}`))
  const portAt = argv.indexOf('-p')
  assert.ok(portAt > 0)
  assert.equal(argv[portAt + 1], '2222')
  assert.equal(argv.at(-2), 'lab')
  const command = argv.at(-1)
  assert.match(command, /^umask 077; /)
  assert.match(command, /WAKEY_HOME='\/data\/michael\/wakeywakey\/state'/)
  assert.match(command, /stream --after 12 --keepalive 15/)
  assert.match(streamCommand(remoteRecord(), 0), /--after 0/)
  const withHost = streamArgv(remoteRecord(), 0, 15, 'MINH-LAPTOP').at(-1)
  assert.match(withHost, /--client-host 'MINH-LAPTOP'/)
})

test('start opens one ssh stream per remote at its persisted cursor', () => {
  const dir = workdir()
  fs.writeFileSync(path.join(dir, 'remote-cursors.json'), JSON.stringify({ lab: 41 }))
  const clock = fakeClock()
  const { spawn, children } = fakeSpawn()
  const streams = new RemoteStreams({
    home: dir,
    remotes: { lab: remoteRecord(), gpu: remoteRecord({ name: 'gpu', ssh: 'gpu' }) },
    spawn,
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    random: () => 0.5,
  })
  streams.start()
  assert.equal(children.length, 2)
  assert.match(children[0].args.at(-1), /--after 41/)
  assert.match(children[1].args.at(-1), /--after 0/)
  assert.equal(children[0].args.at(-2), 'lab')
  assert.equal(children[1].args.at(-2), 'gpu')
})

test('events are forwarded with their remote name; keepalive is ignored', () => {
  const { streams, children, events } = makeStreams({ lab: remoteRecord() })
  streams.start()
  const child = children[0]
  child.stdout.emit('data', Buffer.from('{"type":"keepalive","ts":1}\n'))
  child.stdout.emit('data', Buffer.from('{"seq":7,"type":"finished","job":"j1","session":"s1"}\n'))
  assert.equal(events.length, 1)
  assert.equal(events[0].remote, 'lab')
  assert.equal(events[0].seq, 7)
})

test('replayed seq at or below the cursor is dropped', () => {
  const { streams, dir, children, events } = makeStreams({ lab: remoteRecord() })
  fs.writeFileSync(path.join(dir, 'remote-cursors.json'), JSON.stringify({ lab: 5 }))
  streams.cursors = streams._readCursors()
  streams.start()
  children[0].stdout.emit('data', Buffer.from('{"seq":5,"type":"finished","session":"s"}\n'))
  children[0].stdout.emit('data', Buffer.from('{"seq":6,"type":"finished","session":"s"}\n'))
  assert.deepEqual(events.map((event) => event.seq), [6])
})

test('cursor advances only after acknowledge', () => {
  const { streams, dir, children, events } = makeStreams({ lab: remoteRecord() })
  streams.start()
  children[0].stdout.emit('data', Buffer.from('{"seq":9,"type":"finished","session":"s"}\n'))
  const cursorFile = path.join(dir, 'remote-cursors.json')
  assert.equal(fs.existsSync(cursorFile) ? JSON.parse(fs.readFileSync(cursorFile, 'utf8')).lab : 0, 0)
  streams.acknowledge(events)
  assert.equal(JSON.parse(fs.readFileSync(cursorFile, 'utf8')).lab, 9)
})

test('cursor-reset rewinds the cursor and replays are deduped by seq', () => {
  const { streams, dir, children, events } = makeStreams({ lab: remoteRecord() })
  fs.writeFileSync(path.join(dir, 'remote-cursors.json'), JSON.stringify({ lab: 20 }))
  streams.cursors = streams._readCursors()
  streams.start()
  children[0].stdout.emit('data', Buffer.from('{"type":"cursor-reset","after":20,"max_seq":3}\n'))
  assert.equal(streams.cursorOf('lab'), 0)
  children[0].stdout.emit('data', Buffer.from('{"seq":1,"type":"finished","session":"s"}\n'))
  assert.equal(events.length, 1)
})

test('a dropped stream reconnects with exponential backoff', () => {
  const { streams, clock, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  assert.equal(children.length, 1)
  children[0].emit('exit', 1, null)
  const first = clock.timers.find((timer) => !timer.cleared && !timer.fired && timer.ms >= 800 && timer.ms <= 1200)
  assert.ok(first && first.ms >= 800 && first.ms <= 1200, `first delay ${first?.ms}`)
  clock.advance(first.ms)
  assert.equal(children.length, 2)
  children[1].emit('exit', 1, null)
  const second = clock.timers.filter((timer) => !timer.fired && !timer.cleared)
    .find((timer) => timer.ms >= 1600 && timer.ms <= 2400)
  assert.ok(second, 'second reconnect delay doubles')
})

test('a silent stream is killed by the half-open watchdog', () => {
  const { streams, clock, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  clock.advance(30_001) // watchdog at 30 s: last line 0, limit 60 s -> re-arm
  assert.equal(children[0].killed, false)
  clock.advance(30_001) // now past 60 s without lines -> kill
  assert.equal(children[0].killed, true)
})

test('stop kills children and prevents reconnects', () => {
  const { streams, clock, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  streams.stop()
  assert.equal(children[0].killed, true)
  const before = clock.timers.filter((timer) => !timer.fired && !timer.cleared).length
  children[0].emit('exit', 0, null)
  assert.equal(clock.timers.filter((timer) => !timer.fired && !timer.cleared).length, before)
})

test('streamCommand exports the server guard environment', () => {
  const command = streamCommand(remoteRecord({ owner: 'michael' }), 0)
  assert.match(command, /^umask 077; WAKEY_HOME=/)
  assert.match(command, /WAKEY_SERVER=1/)
  assert.match(command, /WAKEY_DIR='\/data\/michael\/wakeywakey'/)
  assert.match(command, /WAKEY_OWNER='michael'/)
  assert.match(streamCommand(remoteRecord(), 0), /WAKEY_OWNER=\$\(id -un\)/)
})

test('RemoteStreams passes the laptop hostname to each stream', () => {
  const { streams, children } = makeStreams({ lab: remoteRecord() }, { clientHost: 'MINH-LAPTOP' })
  streams.start()
  assert.equal(children.length, 1)
  assert.match(children[0].args.at(-1), /--client-host 'MINH-LAPTOP'/)
})

test('sync applies remotes.json changes without touching unchanged streams', () => {
  const { streams, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  assert.equal(children.length, 1)
  streams.sync({ gpu: remoteRecord({ name: 'gpu', ssh: 'gpu' }) })
  assert.equal(children.length, 2)
  assert.equal(children[0].killed, true, 'removed remote is disconnected')
  assert.equal(children[1].args.at(-2), 'gpu')
  streams.sync({ gpu: remoteRecord({ name: 'gpu', ssh: 'gpu' }) })
  assert.equal(children.length, 2, 'unchanged remote is not restarted')
})

test('a stopped stream (STOP file) is not reconnected', () => {
  const { streams, clock, children, logs } = makeStreams({ lab: remoteRecord() })
  streams.start()
  children[0].stdout.emit('data', Buffer.from('{"type":"stopped","reason":"STOP"}\n'))
  assert.equal(children[0].killed, true)
  children[0].emit('exit', 0, null)
  clock.advance(120_000)
  assert.equal(children.length, 1, 'no reconnect after STOP')
  assert.ok(logs.some((line) => line.includes('not reconnecting')))
})

test('bridge ingest dedupes by (remote, seq) and ack advances the cursor hook', () => {
  const dir = workdir()
  const clock = fakeClock()
  const bridge = new WakeyBridge({
    home: dir,
    getAgent: () => undefined,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    now: clock.now,
  })
  const acked = []
  bridge.onDelivered = (batch) => acked.push(...batch)
  const event = { id: 'd-test:3', remote: 'lab', seq: 3, type: 'finished', job: 'j', session: 's' }
  bridge.ingest(event)
  bridge.ingest({ ...event })
  bridge.pump()
  assert.equal(bridge.state.pending.s.length, 1)
  bridge._ack('s', bridge.state.pending.s, { jobs: new Set(), notes: [], delivered: 1 })
  assert.deepEqual(acked.map((item) => item.id), ['d-test:3'])
})

test('one remote never has two live child streams', () => {
  const { streams, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  streams.connect('lab')
  streams.connect('lab')
  assert.equal(children.length, 1)
})

test('an old child exiting after a restart cannot disturb the new stream', () => {
  const { streams, clock, children } = makeStreams({ lab: remoteRecord() })
  streams.start()
  const first = children[0]
  streams.sync({ lab: remoteRecord({ dir: '/data/michael/other' }) })
  assert.equal(first.killed, true, 'the changed record restarts the stream')
  assert.equal(children.length, 2)
  const second = children[1]
  first.emit('exit', 1, null) // late exit from the child that was replaced
  assert.equal(streams.children.get('lab'), second)
  clock.advance(120_000)
  assert.equal(children.length, 2, 'a stale exit must not schedule a reconnect')
})

test('two concurrent streams delivering the same (remote, seq) yield one delivery', () => {
  const dir = workdir()
  const clock = fakeClock()
  const bridge = new WakeyBridge({
    home: dir,
    getAgent: () => undefined,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    now: clock.now,
  })
  const makeStream = () => {
    const { spawn } = fakeSpawn()
    return new RemoteStreams({
      home: dir,
      remotes: { lab: remoteRecord() },
      onEvent: (event) => bridge.ingest(event),
      spawn,
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
      random: () => 0.5,
    })
  }
  const first = makeStream()
  const second = makeStream()
  const line = JSON.stringify({ id: 'd-test:5', seq: 5, type: 'finished', job: 'j', session: 's' })
  first._onLine('lab', line)
  second._onLine('lab', line)
  bridge.pump()
  assert.equal(bridge.state.pending.s.length, 1)
  assert.equal(bridge.state.pending.s[0].id, 'd-test:5')
})

test('a keepalive line is forwarded with its daemon heartbeats', () => {
  const { streams, children, events } = makeStreams({ lab: remoteRecord() })
  const seen = []
  streams.onKeepalive = (name, event) => seen.push({ name, event })
  streams.start()
  const child = children[0]
  child.stdout.emit('data', JSON.stringify({
    type: 'keepalive', last_seq: 7,
    daemons: [{ project: 'dense', mode: 'shadow', poll_s: 60, age_s: 190 }],
  }) + '\n')
  assert.equal(seen.length, 1)
  assert.equal(seen[0].name, 'lab')
  assert.equal(seen[0].event.daemons[0].age_s, 190)
  // a keepalive is not an event and never advances the delivery cursor
  assert.equal(events.length, 0)
})
