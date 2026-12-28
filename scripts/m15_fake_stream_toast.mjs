#!/usr/bin/env node
/**
 * M15 drill: one real WakeyBridge process, an isolated home, a synthetic stream
 * health source, the real clock, and real Windows toast dispatch.
 *
 * There is no RemoteStreams object here: this process cannot open ssh, reach
 * the lab, or read/write the real .wakey directory. The only non-local action
 * is the same showWindowsToast() call the installed plugin uses.
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { WakeyBridge } from '../plugin/wakey-bridge.js'
import { showWindowsToast } from '../plugin/notify.js'

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const tmpRoot = path.resolve(repo, '.tmp')
const stamp = new Date().toISOString().replace(/[-:.]/g, '')
const home = path.resolve(tmpRoot, `m15-fake-stream-${stamp}`)
if (!home.startsWith(tmpRoot + path.sep)) throw new Error(`drill home is outside .tmp: ${home}`)

// The hidden PowerShell child inherits these too; nothing in this drill writes C:.
fs.mkdirSync(home, { recursive: true })
process.env.TEMP = tmpRoot
process.env.TMP = tmpRoot

const FAIL_MS = 12 * 60 * 1000
const EXPECTED_MS = 10 * 60 * 1000
const startedAt = Date.now()
const notices = []
const logPath = path.join(home, 'm15-events.json')
const flush = () => fs.writeFileSync(logPath, JSON.stringify({
  home, pid: process.pid, startedAt, startedAtIso: new Date(startedAt).toISOString(),
  failMs: FAIL_MS, expectedProblemMs: EXPECTED_MS, notices,
}, null, 2) + '\n')

console.log(`M15_HOME=${home}`)
console.log(`M15_STARTED=${new Date(startedAt).toISOString()}`)
flush()

const fakeStreamHealth = () => {
  const now = Date.now()
  if (now - startedAt < FAIL_MS) {
    // Every poll reports the same synthetic failing stream: disconnected,
    // repeated reconnects and an unstable_since that never moves forward.
    return { lab: {
      connected: false, last_line_at: startedAt, stable: false, unhealthy: true,
      reconnects: 2, unstable_since: startedAt, last_connected_at: 0,
    } }
  }
  return { lab: {
    connected: true, last_line_at: now, stable: true, unhealthy: false,
    reconnects: 0, unstable_since: 0, last_connected_at: now, last_stable_at: now,
  } }
}

const bridge = new WakeyBridge({
  home,
  hostId: `m15-fake-stream-${process.pid}`,
  getAgent: () => undefined,
  listSessions: () => [],
  makeMessage: ({ text, session }) => ({ role: 'user', session, text }),
  getStreamHealth: fakeStreamHealth,
  pollMs: 1000,
  coalesceSeconds: 0,
  dryRun: false,
  now: () => Date.now(),
  logFile: path.join(home, 'wakey-plugin.log'),
  playbooksEnabled: false,
  notify: (note) => {
    const at = Date.now()
    const dispatched = showWindowsToast(note)
    const record = {
      receivedAt: at, receivedAtIso: new Date(at).toISOString(),
      elapsedMs: at - startedAt, title: note.title, body: note.body, dispatched,
    }
    notices.push(record)
    flush()
    console.log(`M15_TOAST=${JSON.stringify(record)}`)
    return dispatched
  },
})

const finish = (why) => {
  clearTimeout(finishTimer)
  clearTimeout(deadline)
  bridge.stop()
  const ok = notices.length === 2
    && notices[0].dispatched === true && notices[0].title === 'WakeyWakey health'
    && notices[0].body.includes('stream lab is unhealthy')
    && notices[0].elapsedMs > EXPECTED_MS
    && notices[1].dispatched === true
    && notices[1].title === 'WakeyWakey health recovered'
    && notices[1].body === 'stream lab recovered: stable connection again'
    && notices[1].elapsedMs >= FAIL_MS
  flush()
  console.log(`M15_RESULT=${JSON.stringify({ ok, why, notices: notices.length, finishAt: new Date().toISOString() })}`)
  process.exitCode = ok ? 0 : 1
}

bridge.start()
// The bridge's poll timer is unref'd. These two ref'd timers keep this process
// alive in real time and make a missed recovery an explicit nonzero failure.
const finishTimer = setTimeout(() => finish('12-minute recovery window elapsed'), FAIL_MS + 15_000)
const deadline = setTimeout(() => {
  clearTimeout(finishTimer)
  finish('13-minute drill deadline elapsed without the expected twice-only notices')
}, FAIL_MS + 60_000)
process.on('SIGINT', () => { clearTimeout(finishTimer); clearTimeout(deadline); finish('interrupted') })
process.on('SIGTERM', () => { clearTimeout(finishTimer); clearTimeout(deadline); finish('terminated') })
