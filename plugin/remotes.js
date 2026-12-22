/**
 * One ssh event stream per configured remote, feeding the bridge.
 *
 * The remote runs the same zipapp the installer uploads:
 *   ssh <options> <host> "WAKEY_HOME=<home> <python> <pyz> stream --after N --keepalive 15"
 *
 * - the per-remote cursor is persisted in <home>/remote-cursors.json and is
 *   advanced only after the bridge acknowledges delivery (onDelivered);
 * - events keep their remote name; the bridge dedupes by (remote, seq);
 * - a dropped connection reconnects with exponential backoff (1,2,4,...30 s,
 *   jitter) and resets the backoff after a stream stayed up for 60 s;
 * - a stream that stops producing lines for 4 keepalive periods is killed and
 *   reconnected (half-open ssh).
 *
 * Nothing here imports dsh; index.js wires spawn, the clock and the bridge.
 */
import fs from 'node:fs'
import path from 'node:path'
import { spawn as nodeSpawn } from 'node:child_process'

export const CONNECT_TIMEOUT_S = 10
export const KEEPALIVE_S = 15
export const BACKOFF_CAP_MS = 30_000
export const BACKOFF_RESET_MS = 60_000
export const HALF_OPEN_FACTOR = 4

const CURSOR_FILE = 'remote-cursors.json'

export function shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`
}

export function streamCommand(record, cursor, keepaliveSeconds = KEEPALIVE_S, clientHost = '') {
  const python = record.python || 'python3'
  const owner = record.owner ? shellQuote(record.owner) : '$(id -un)'
  const host = clientHost ? ` --client-host ${shellQuote(clientHost)}` : ''
  return `umask 077; WAKEY_HOME=${shellQuote(record.home)} WAKEY_SERVER=1 `
    + `WAKEY_DIR=${shellQuote(record.dir)} WAKEY_OWNER=${owner} ${shellQuote(python)} `
    + `${shellQuote(record.pyz)} stream --after ${Math.max(0, Number(cursor) || 0)} `
    + `--keepalive ${keepaliveSeconds}${host}`
}

export function streamArgv(record, cursor, keepaliveSeconds = KEEPALIVE_S, clientHost = '') {
  const argv = ['ssh', '-o', 'BatchMode=yes', '-o', 'ControlPath=none',
    '-o', `ConnectTimeout=${CONNECT_TIMEOUT_S}`]
  if (record.port) argv.push('-p', String(record.port))
  argv.push(String(record.ssh), streamCommand(record, cursor, keepaliveSeconds, clientHost))
  return argv
}

export class RemoteStreams {
  constructor({ home, remotes, onEvent, onDelivered, onKeepalive, spawn = nodeSpawn,
                now = Date.now,
                setTimer = (fn, ms) => setTimeout(fn, ms),
                clearTimer = (handle) => clearTimeout(handle),
                log = () => {}, keepaliveSeconds = KEEPALIVE_S, random = Math.random,
                clientHost = '' }) {
    this.home = home
    this.remotes = remotes || {}
    this.onEvent = onEvent || (() => {})
    this.onDelivered = onDelivered || (() => {})
    this.onKeepalive = onKeepalive || (() => {})
    this.spawn = spawn
    this.now = now
    this.setTimer = setTimer
    this.clearTimer = clearTimer
    this.log = log
    this.keepaliveSeconds = keepaliveSeconds
    this.random = random
    this.clientHost = clientHost
    this.cursorPath = path.join(home, CURSOR_FILE)
    this.cursors = this._readCursors()
    this.children = new Map()
    this.buffers = new Map()
    this.timers = new Map()
    this.attempts = new Map()
    this.connectedAt = new Map()
    this.lastLineAt = new Map()
    // Time of the last bytes actually received from the server. Reconnect
    // attempts must not make a dead stream look fresh to health checks.
    this.lastDataAt = new Map()
    this.stoppedRemotes = new Set()
    this.stopped = false
  }

  start() {
    try {
      fs.mkdirSync(this.home, { recursive: true })
    } catch {
      // the bridge creates it too; a read-only dir only costs the cursor file
    }
    for (const name of Object.keys(this.remotes)) this.connect(name)
  }

  /** Runtime stream telemetry persisted by WakeyBridge for `wakey health`. */
  health() {
    const out = {}
    for (const name of Object.keys(this.remotes)) {
      out[name] = {
        connected: this.children.has(name) && !this.stopped && !this.stoppedRemotes.has(name),
        last_line_at: this.lastDataAt.get(name) || 0,
        last_connected_at: this.connectedAt.get(name) || 0,
      }
    }
    return out
  }

  /**
   * Apply a changed remotes.json without a dsh restart: drop vanished/changed
   * records, connect new ones. Unchanged streams are left alone.
   */
  sync(remotes) {
    const next = remotes && typeof remotes === 'object' ? remotes : {}
    for (const name of Object.keys(this.remotes)) {
      if (!next[name] || JSON.stringify(next[name]) !== JSON.stringify(this.remotes[name])) {
        this._disconnect(name)
      }
    }
    this.remotes = { ...next }
    for (const name of Object.keys(this.remotes)) {
      if (!this.children.has(name) && !this.timers.has(name)) this.connect(name)
    }
  }

  _disconnect(name) {
    const timer = this.timers.get(name)
    if (timer) {
      this.clearTimer(timer)
      this.timers.delete(name)
    }
    try {
      this.children.get(name)?.kill()
    } catch {
      // already gone
    }
    this.children.delete(name)
    this.stoppedRemotes.delete(name)
  }

  stop() {
    this.stopped = true
    for (const timer of this.timers.values()) this.clearTimer(timer)
    this.timers.clear()
    for (const child of this.children.values()) {
      try {
        child.kill()
      } catch {
        // already gone
      }
    }
    this.children.clear()
  }

  // -- cursors -------------------------------------------------------------

  cursorOf(name) {
    return Math.max(0, Number(this.cursors[name]) || 0)
  }

  _readCursors() {
    try {
      const raw = JSON.parse(fs.readFileSync(this.cursorPath, 'utf8'))
      return raw && typeof raw === 'object' ? raw : {}
    } catch {
      return {}
    }
  }

  _writeCursors() {
    try {
      fs.mkdirSync(this.home, { recursive: true })
      const tmp = `${this.cursorPath}.tmp`
      fs.writeFileSync(tmp, JSON.stringify(this.cursors))
      fs.renameSync(tmp, this.cursorPath)
    } catch (err) {
      this.log(`wakey-dsh: could not persist remote cursors: ${err.message}`)
    }
  }

  /** Called by the bridge after a delivery batch was acknowledged. */
  acknowledge(batch) {
    let changed = false
    for (const event of batch || []) {
      if (!event || typeof event.remote !== 'string') continue
      const name = event.remote
      const seq = Number(event.seq)
      if (!Number.isFinite(seq)) continue
      if (seq > this.cursorOf(name)) {
        this.cursors[name] = seq
        changed = true
      }
    }
    if (changed) this._writeCursors()
  }

  // -- connection ----------------------------------------------------------

  connect(name) {
    if (this.stopped || this.stoppedRemotes.has(name)) return
    if (this.children.has(name)) return // one live stream child per remote
    const record = this.remotes[name]
    if (!record || !record.ssh) {
      this.log(`wakey-dsh: remote ${name} has no ssh target; skipped`)
      return
    }
    const argv = streamArgv(record, this.cursorOf(name), this.keepaliveSeconds, this.clientHost)
    this.log(`wakey-dsh: remote ${name}: ${argv.slice(0, -1).join(' ')} "<stream>"`)
    let child
    try {
      child = this.spawn(argv[0], argv.slice(1), {
        stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
      })
    } catch (err) {
      this._scheduleReconnect(name, `spawn failed: ${err.message}`)
      return
    }
    this.children.set(name, child)
    this.buffers.set(name, '')
    this.connectedAt.set(name, this.now())
    this.lastLineAt.set(name, this.now())
    this._armWatchdog(name)

    child.stdout?.on('data', (chunk) => this._onData(name, chunk))
    child.stderr?.on('data', (chunk) => {
      const text = chunk.toString('utf8').trim()
      if (text) this.log(`wakey-dsh: remote ${name} stderr: ${text.slice(-400)}`)
    })
    child.on?.('error', (err) => {
      this._logOnce(name, `remote ${name} stream error: ${err.message}`)
    })
    child.on?.('exit', (code, signal) => this._onExit(name, child, code, signal))
  }

  _onData(name, chunk) {
    this.lastLineAt.set(name, this.now())
    this.lastDataAt.set(name, this.now())
    const buffer = (this.buffers.get(name) || '') + chunk.toString('utf8')
    const lines = buffer.split('\n')
    this.buffers.set(name, lines.pop() ?? '')
    for (const line of lines) this._onLine(name, line)
  }

  _onLine(name, line) {
    if (!line.trim()) return
    let event
    try {
      event = JSON.parse(line)
    } catch {
      return
    }
    if (!event || typeof event !== 'object') return
    const type = event.type || 'event'
    if (type === 'keepalive') {
      this.onKeepalive(name, event)
      return
    }
    if (type === 'stopped') {
      this.log(`wakey-dsh: remote ${name}: ${event.reason || 'STOP'}; stream closed, not reconnecting`)
      this.stoppedRemotes.add(name)
      try {
        this.children.get(name)?.kill()
      } catch {
        // exit handler sees stoppedRemotes and stays quiet
      }
      return
    }
    if (type === 'cursor-reset') {
      const maxSeq = Number(event.max_seq) || 0
      this.log(`wakey-dsh: remote ${name}: cursor reset (server max_seq=${maxSeq}); replaying`)
      if (this.cursorOf(name) !== 0) {
        this.cursors[name] = 0
        this._writeCursors()
      }
      return
    }
    if (Number.isFinite(Number(event.seq)) && Number(event.seq) <= this.cursorOf(name)) {
      return // already delivered (replay after cursor reset)
    }
    this.onEvent({ ...event, remote: name })
  }

  _onExit(name, child, code, signal) {
    // An old child exiting after a restart must not touch the new one.
    if (this.children.get(name) !== child) return
    this.children.delete(name)
    for (const key of [name, `watchdog:${name}`]) {
      const timer = this.timers.get(key)
      if (timer) {
        this.clearTimer(timer)
        this.timers.delete(key)
      }
    }
    if (this.stopped) return
    if (this.stoppedRemotes.has(name)) {
      this.log(`wakey-dsh: remote ${name}: stopped by STOP file; not reconnecting`)
      return
    }
    const upFor = this.now() - (this.connectedAt.get(name) ?? 0)
    if (upFor >= BACKOFF_RESET_MS) this.attempts.set(name, 0)
    this._scheduleReconnect(name, `stream exited (code ${code}${signal ? `, ${signal}` : ''}) after ${Math.round(upFor / 1000)} s`)
  }

  _scheduleReconnect(name, why) {
    if (this.stopped) return
    const attempt = (this.attempts.get(name) || 0) + 1
    this.attempts.set(name, attempt)
    const base = Math.min(BACKOFF_CAP_MS, 1000 * 2 ** (attempt - 1))
    const delay = Math.round(base * (0.8 + this.random() * 0.4))
    this.log(`wakey-dsh: remote ${name}: ${why}; reconnect ${attempt} in ${delay}ms`)
    const timer = this.setTimer(() => {
      this.timers.delete(name)
      this.connect(name)
    }, delay)
    this.timers.set(name, timer)
  }

  _armWatchdog(name) {
    const key = `watchdog:${name}`
    const previous = this.timers.get(key)
    if (previous) this.clearTimer(previous)
    const limit = this.keepaliveSeconds * 1000 * HALF_OPEN_FACTOR
    const timer = this.setTimer(() => {
      if (this.stopped) return
      const last = this.lastLineAt.get(name) ?? 0
      if (this.now() - last > limit) {
        this.log(`wakey-dsh: remote ${name}: no lines for ${Math.round((this.now() - last) / 1000)} s; reconnecting`)
        try {
          this.children.get(name)?.kill()
        } catch {
          // exit handler reconnects
        }
      } else {
        this._armWatchdog(name)
      }
    }, Math.max(1000, Math.floor(limit / 2)))
    this.timers.set(key, timer)
  }

  _logOnce(name, message) {
    const key = `logged:${name}`
    if (this.lastLogged === key) return
    this.lastLogged = key
    this.log(message)
  }
}
