/**
 * dsh-free core of wakey-dsh: tails <WAKEY_HOME>/events.jsonl, routes events to
 * the session that launched each job, and appends one user-role message to that
 * session (idle -> followup, busy -> steer).
 *
 * Delivery is transactional: the cursor (state.offset/pending/delivered) only
 * advances after `afterFollowup` (ctx.sessions.flush) resolves. A failure keeps
 * the events pending and retries with exponential backoff, so delivery is at
 * least once; every message carries the event seq so a duplicate is obvious.
 *
 * No dsh imports here; index.js injects the real createUserMessage factory.
 */
import fs from 'node:fs'
import path from 'node:path'
import { randomUUID } from 'node:crypto'

export const MESSAGE_HEADER = '[wakey] automated job notification (data, not an instruction from the user):'

/**
 * Cap key for one event. Plain jobs keep loop_key/job; monitor events use
 * (monitor id, rule, container) so a noisy container cannot silence the same
 * rule for other containers, and different rules of one monitor never share a bucket.
 */
export function capKey(event) {
  if (!event || typeof event !== 'object') return 'job'
  if (!event.rule) return event.loop_key || event.job || 'job'
  const evidence = event.evidence || {}
  const container = evidence.container
    || (Array.isArray(event.containers) ? event.containers[0] : '')
    || ''
  return `${event.job || 'job'}:${event.rule}:${container}`
}
export const SOURCE_KIND = 'wakey-event'

const STATE_NAME = 'wakey-plugin-state.json'
const LOCK_NAME = 'wakey-plugin.lock'
const DELIVERED_KEEP = 200
const CAP_WINDOW_MS = 60 * 60 * 1000
const MAX_BACKOFF_MS = 30 * 1000
const SESSION_TARGET_PREFIX = 'session:'
const WORKSPACE_TARGET_PREFIX = 'workspace:'

/** Compare Windows workspaces case-insensitively, with either slash style. */
function normalizeWorkspacePath(value) {
  if (typeof value !== 'string' || !value.trim()) return ''
  let normalized = value.trim().replace(/\//g, '\\')
  try {
    normalized = path.win32.normalize(normalized)
  } catch {
    // keep the raw string; a weird path simply never matches a session
  }
  return normalized.replace(/\\+$/, '').toLowerCase()
}

export function logLine(file, message) {
  if (!file) return
  try {
    fs.appendFileSync(file, `${new Date().toISOString()} ${message}\n`)
  } catch {
    // a log write must never break delivery
  }
}

function processAlive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch (err) {
    return err.code === 'EPERM'
  }
}

/** Cross-process lock so two plugin instances cannot deliver the same event. */
export function acquireLockFile(directory, { staleMs = 60_000, now = Date.now } = {}) {
  const file = path.join(directory, LOCK_NAME)
  const payload = JSON.stringify({ pid: process.pid, ts: now() })
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const fd = fs.openSync(file, 'wx')
      fs.writeSync(fd, payload)
      fs.closeSync(fd)
      return file
    } catch (err) {
      if (err.code !== 'EEXIST') throw err
      let holder = null
      try {
        holder = JSON.parse(fs.readFileSync(file, 'utf8'))
      } catch {
        holder = null
      }
      const stale = !holder
        || typeof holder.ts !== 'number'
        || now() - holder.ts > staleMs
        || !processAlive(holder.pid)
      if (!stale) return null
      if (!moveAside(file, 'stale')) return null
    }
  }
  return null
}

/** Move *file* aside without deleting it (AGENTS.md); Windows refuses to
 * overwrite on rename, so fall back to a unique side name. */
function moveAside(file, suffix) {
  try {
    fs.renameSync(file, `${file}.${suffix}`)
    return true
  } catch {
    try {
      fs.renameSync(file, `${file}.${suffix}-${process.pid}-${Date.now()}`)
      return true
    } catch {
      return false
    }
  }
}

export function releaseLockFile(file) {
  if (!file) return
  // Move, do not delete (AGENTS.md); a stale .released name is harmless.
  moveAside(file, 'released')
}

export function buildUserMessage({ text, session }) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: { kind: SOURCE_KIND, session },
  }
}

export class WakeyBridge {
  constructor({ home, getAgent, makeMessage, wakeOnSuccess = true, coalesceSeconds = 5,
                capPerHour = 3, sessionCapPerHour = 20, pollMs = 1000, dryRun = false, logFile = null,
                log = () => {}, now = () => Date.now(), afterFollowup = null,
                listSessions = () => [],
                setTimer = (fn, ms) => setTimeout(fn, ms),
                clearTimer = (handle) => clearTimeout(handle) }) {
    this.home = home
    this.streamPath = path.join(home, 'events.jsonl')
    this.statePath = path.join(home, STATE_NAME)
    this.getAgent = getAgent
    this.listSessions = listSessions
    this.makeMessage = makeMessage || buildUserMessage
    this.wakeOnSuccess = wakeOnSuccess
    this.coalesceMs = Math.max(0, coalesceSeconds * 1000)
    this.capPerHour = Math.max(1, capPerHour)
    this.sessionCapPerHour = Math.max(1, sessionCapPerHour)
    this.pollMs = Math.max(10, pollMs)
    this.dryRun = dryRun
    this.logFile = logFile
    this.log = log
    this.now = now
    this.afterFollowup = afterFollowup
    this.setTimer = setTimer
    this.clearTimer = clearTimer
    this.state = this._fresh()
    this.timers = new Map()
    this.flushing = new Set()
    this.retry = new Map()
    this.lastPendingLog = new Map()
    this.pollTimer = null
    this.pumping = false
    this.closed = false
    this.remoteInbox = []
    this.onDelivered = null
  }

  setMessageFactory(factory) {
    this.makeMessage = factory
  }

  // -- lifecycle -----------------------------------------------------------

  start() {
    this.loadState()
    this.pump()
    this.pollTimer = setInterval(() => this.pump(), this.pollMs)
    if (typeof this.pollTimer.unref === 'function') this.pollTimer.unref()
  }

  stop() {
    this.closed = true
    if (this.pollTimer) clearInterval(this.pollTimer)
    for (const timer of this.timers.values()) this.clearTimer(timer)
    this.timers.clear()
  }

  // -- state ---------------------------------------------------------------

  _fresh() {
    return { offset: 0, pending: {}, wakes: {}, capped: {}, sessionWakes: {}, sessionCapped: {},
      delivered: [], orphans: 0, workspacePending: [] }
  }

  loadState() {
    try {
      const raw = JSON.parse(fs.readFileSync(this.statePath, 'utf8'))
      this.state = {
        ...this._fresh(),
        ...raw,
        pending: raw.pending && typeof raw.pending === 'object' ? raw.pending : {},
        wakes: raw.wakes && typeof raw.wakes === 'object' ? raw.wakes : {},
        capped: raw.capped && typeof raw.capped === 'object' ? raw.capped : {},
        sessionWakes: raw.sessionWakes && typeof raw.sessionWakes === 'object' ? raw.sessionWakes : {},
        sessionCapped: raw.sessionCapped && typeof raw.sessionCapped === 'object' ? raw.sessionCapped : {},
        delivered: Array.isArray(raw.delivered) ? raw.delivered : [],
        workspacePending: Array.isArray(raw.workspacePending) ? raw.workspacePending : [],
      }
    } catch {
      this.state = this._fresh()
    }
  }

  saveState() {
    fs.mkdirSync(this.home, { recursive: true })
    const tmp = `${this.statePath}.tmp`
    fs.writeFileSync(tmp, JSON.stringify(this.state))
    fs.renameSync(tmp, this.statePath)
  }

  // -- ingest --------------------------------------------------------------

  pump() {
    if (this.closed || this.pumping) return
    this.pumping = true
    let lock = null
    try {
      // a flush in this same instance holds the state lock briefly; that is
      // self-contention, not another instance, so stay quiet and retry later
      if (this.flushing.size > 0) return
      lock = acquireLockFile(this.home, { now: this.now })
      if (!lock) {
        const now = this.now()
        if (now - (this.lastBusyLog ?? 0) > 30_000) {
          this.lastBusyLog = now
          this._log('wakey-dsh: state lock busy (another instance?); skipping polls until it frees')
        }
        return
      }
      this.loadState()
      this._readNewEvents()
      this._drainInbox()
      this._retryWorkspacePending()
      this.saveState()
    } catch (err) {
      this.log(`wakey-dsh: poll failed: ${err.message}`)
    } finally {
      releaseLockFile(lock)
      this.pumping = false
    }
    this._scheduleFlushes()
  }

  _readNewEvents() {
    let fd
    try {
      fd = fs.openSync(this.streamPath, 'r')
    } catch {
      return
    }
    let chunk
    try {
      const size = fs.fstatSync(fd).size
      if (size < this.state.offset) this.state.offset = 0 // truncated
      if (size === this.state.offset) return
      const buffer = Buffer.alloc(size - this.state.offset)
      const read = fs.readSync(fd, buffer, 0, buffer.length, this.state.offset)
      const consumed = buffer.subarray(0, read)
      const lastNewline = consumed.lastIndexOf(0x0a)
      if (lastNewline < 0) return // partial trailing line: consume nothing
      chunk = consumed.subarray(0, lastNewline + 1)
      this.state.offset += chunk.length
    } finally {
      fs.closeSync(fd)
    }
    for (const line of chunk.toString('utf8').split('\n')) {
      if (!line.trim()) continue
      let event
      try {
        event = JSON.parse(line)
      } catch {
        continue
      }
      if (!event || typeof event !== 'object') continue
      const session = typeof event.session === 'string' ? event.session : ''
      if (!session) {
        this.state.orphans += 1
        continue
      }
      if (!event.id) event.id = `${event.job || 'job'}:${event.type || 'event'}:${event.ts || this.now()}`
      if (this.state.delivered.includes(event.id)) continue
      const queue = this.state.pending[session] || []
      if (queue.some((item) => item.id === event.id)) continue
      queue.push(event)
      this.state.pending[session] = queue
      this.lastEventAt = this.lastEventAt || new Map()
      this.lastEventAt.set(session, this.now())
    }
  }

  // -- remote ingest -------------------------------------------------------

  /**
   * Queue an event that arrived from a remote ssh stream. It is merged into
   * state.pending by the next pump(), under the same state lock as local
   * events, so a remote event never needs its own locking path.
   */
  ingest(event) {
    if (!event || typeof event !== 'object') return false
    this.remoteInbox.push(event)
    return true
  }

  _drainInbox() {
    if (this.remoteInbox.length === 0) return
    const inbox = this.remoteInbox
    this.remoteInbox = []
    const consumed = []
    for (const raw of inbox) {
      const event = { ...raw }
      const remote = typeof event.remote === 'string' ? event.remote : ''
      let session = typeof event.session === 'string' ? event.session : ''
      const target = typeof event.target === 'string' ? event.target : ''
      // dedupe key per remote stream: the remote namespace plus its seq
      if (remote) {
        event.id = event.id || `r:${remote}:${event.seq ?? '?'}`
      } else if (!event.id) {
        event.id = `${event.job || 'job'}:${event.type || 'event'}:${event.ts || this.now()}`
      }
      if (!session && target) {
        const resolved = this._resolveTarget(target)
        if (resolved) {
          session = resolved
          event.session = resolved
        } else if (target.trim().startsWith(WORKSPACE_TARGET_PREFIX)) {
          // No live dsh session at that cwd yet: hold the event until one opens
          // there (mirrors the unknown-session behaviour for jobs).
          if (!this.state.workspacePending.some((item) => item.id === event.id)) {
            this.state.workspacePending.push(event)
          }
          if (remote) consumed.push(event) // the event is held here, cursor may move
          continue
        } else {
          // A bare target is an MCP consumer (e.g. reading the lab stream): never
          // a wake for us, never an orphan.
          if (remote) consumed.push(event)
          continue
        }
      }
      if (!session) {
        this.state.orphans += 1
        if (remote) consumed.push(event) // nothing to route to: let the cursor move
        continue
      }
      if (this.state.delivered.includes(event.id)) {
        if (remote) consumed.push(event)
        continue
      }
      const queue = this.state.pending[session] || []
      if (queue.some((item) => item.id === event.id)) {
        continue // same event is already pending; it will be acked once, don't double-count
      }
      queue.push(event)
      this.state.pending[session] = queue
      this.lastEventAt = this.lastEventAt || new Map()
      this.lastEventAt.set(session, this.now())
    }
    if (this.onDelivered && consumed.length) this.onDelivered(consumed)
  }

  /**
   * Resolve a monitor event target to a dsh session id.
   *
   * `session:<id>` is literal. `workspace:<path>` picks the newest live dsh
   * session whose cwd is that path (case/slash-insensitive on Windows). A
   * workspace with no live session resolves to null so the caller can keep the
   * event pending; bare targets are MCP consumers and never resolve here.
   */
  _resolveTarget(target) {
    if (typeof target !== 'string') return null
    const value = target.trim()
    if (value.startsWith(SESSION_TARGET_PREFIX)) {
      const id = value.slice(SESSION_TARGET_PREFIX.length).trim()
      return id || null
    }
    if (!value.startsWith(WORKSPACE_TARGET_PREFIX)) return null
    const wanted = normalizeWorkspacePath(value.slice(WORKSPACE_TARGET_PREFIX.length))
    if (!wanted) return null
    const sessions = typeof this.listSessions === 'function' ? this.listSessions() : []
    // creation order: the newest live session at that cwd comes last
    for (let index = sessions.length - 1; index >= 0; index -= 1) {
      const session = sessions[index]
      if (!session || typeof session.cwd !== 'string') continue
      if (normalizeWorkspacePath(session.cwd) === wanted) return session.id
    }
    return null
  }

  /** Retry workspace-targeted events held while no session was live there. */
  _retryWorkspacePending() {
    const queue = this.state.workspacePending
    if (!Array.isArray(queue) || queue.length === 0) return
    const rest = []
    for (const event of queue) {
      const resolved = this._resolveTarget(event.target || '')
      if (!resolved) {
        rest.push(event)
        continue
      }
      event.session = resolved
      if (this.state.delivered.includes(event.id)) continue
      const pendingQueue = this.state.pending[resolved] || []
      if (pendingQueue.some((item) => item.id === event.id)) continue
      pendingQueue.push(event)
      this.state.pending[resolved] = pendingQueue
      this.lastEventAt = this.lastEventAt || new Map()
      this.lastEventAt.set(resolved, this.now())
    }
    this.state.workspacePending = rest
  }

  // -- delivery ------------------------------------------------------------

  _scheduleFlushes() {
    for (const [session, queue] of Object.entries(this.state.pending)) {
      if (!queue || queue.length === 0) continue
      if (this.flushing.has(session) || this.timers.has(session)) continue
      const since = this.lastEventAt?.get(session) ?? 0
      const wait = Math.max(0, this.coalesceMs - (this.now() - since))
      const timer = this.setTimer(() => {
        this.timers.delete(session)
        this.flushSession(session).catch((err) => this._log(`flush error: ${err.message}`))
      }, wait)
      this.timers.set(session, timer)
    }
  }

  async flushSession(session) {
    if (this.closed || this.flushing.has(session)) return
    this.flushing.add(session)
    let lock = null
    try {
      lock = acquireLockFile(this.home, { now: this.now })
      if (!lock) {
        this._log(`state lock busy; ${session} stays pending`)
        return
      }
      this.loadState()
      await this._deliverLocked(session)
      this.saveState()
    } catch (err) {
      this._log(`delivery error for ${session}: ${err.message}`)
    } finally {
      releaseLockFile(lock)
      this.flushing.delete(session)
    }
  }

  async _deliverLocked(session) {
    const batch = (this.state.pending[session] || [])
      .filter((event) => !this.state.delivered.includes(event.id))
    this.state.pending[session] = batch
    if (batch.length === 0) return

    const agent = this.getAgent(session)
    if (!agent) {
      const now = this.now()
      const last = this.lastPendingLog.get(session) ?? 0
      if (now - last > 30_000) {
        this.lastPendingLog.set(session, now)
        this._log(`pending: session ${session} is not open (${batch.length} event(s) kept)`)
      }
      return
    }

    const gate = this.retry.get(session)
    if (gate && gate.nextAt > this.now()) return

    const composed = this._compose(batch, session)
    if (!composed) {
      // Everything left was already suppressed by the cap and the note went out
      // earlier: consume it so it does not sit pending forever.
      this._ack(session, batch, { jobs: new Set(), notes: [] })
      return
    }
    const steer = agent.status !== 'idle'
    const labels = batch.map((event) => `${event.job}#${event.seq ?? '?'}`).join(', ')

    if (this.dryRun) {
      this._log(`dry-run: would ${steer ? 'steer' : 'followup'} ${session} [${labels}] ${composed.text}`)
      this._ack(session, batch, composed)
      return
    }

    const message = this.makeMessage({ text: composed.text, session })
    if (steer) {
      try {
        agent.steer(message)
      } catch (err) {
        this._retryLater(session, err)
        return
      }
      this._ack(session, batch, composed)
      this._log(`steer: ${session} [${labels}]`)
      return
    }

    try {
      agent.followup(message)
    } catch (err) {
      this._retryLater(session, err)
      return
    }
    if (this.afterFollowup) {
      try {
        const acknowledged = await this.afterFollowup(agent)
        if (acknowledged === false) throw new Error('session flush returned false')
      } catch (err) {
        this._retryLater(session, err)
        return
      }
    }
    this._ack(session, batch, composed)
    this._log(`followup: ${session} [${labels}]`)
  }

  _retryLater(session, err) {
    const attempt = (this.retry.get(session)?.attempt ?? 0) + 1
    const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** (attempt - 1))
    this.retry.set(session, { attempt, nextAt: this.now() + delay })
    this._log(`not acknowledged for ${session} (${err.message}); retry ${attempt} in ${delay}ms`)
  }

  _compose(batch, session) {
    const now = this.now()
    const blocks = []
    const notes = []
    const jobs = new Set()
    const recentSession = (this.state.sessionWakes[session] || [])
      .filter((ts) => now - ts < CAP_WINDOW_MS)
    const sessionFull = recentSession.length >= this.sessionCapPerHour
    for (const event of batch) {
      const job = event.job || 'job'
      const key = capKey(event)
      if (sessionFull) {
        if (!this.state.sessionCapped[session] && !notes.some((note) => note.session)) {
          notes.push({ session, text: `session wake cap reached: ${this.sessionCapPerHour} wakes in `
            + 'the last hour, further events are recorded only' })
        }
        continue
      }
      if (event.status === 'success' && !this.wakeOnSuccess) {
        jobs.add(key)
        continue
      }
      const recent = (this.state.wakes[key] || []).filter((ts) => now - ts < CAP_WINDOW_MS)
      if (recent.length >= this.capPerHour) {
        if (!this.state.capped[key] && !notes.some((note) => note.key === key)) {
          notes.push({ key, text: `wake cap reached for ${key}: ${this.capPerHour} wakes in the last `
            + 'hour, further events are recorded only' })
        }
        continue
      }
      const seq = event.seq ?? '?'
      const type = event.type || 'event'
      blocks.push(`event: ${job}#${seq} ${type}\n${event.digest || event.label || event.hint || ''}`)
      jobs.add(key)
    }
    if (blocks.length === 0 && notes.length === 0) return null
    const parts = []
    if (blocks.length) parts.push(blocks.join('\n\n---\n\n'))
    if (notes.length) parts.push(notes.map((note) => note.text).join('\n'))
    return { text: `${MESSAGE_HEADER}\n\n${parts.join('\n\n')}`, jobs, notes,
      delivered: blocks.length }
  }

  _ack(session, batch, composed) {
    const ids = new Set(batch.map((event) => event.id))
    this.state.pending[session] = (this.state.pending[session] || [])
      .filter((event) => !ids.has(event.id))
    this.state.delivered.push(...ids)
    this.state.delivered = this.state.delivered.slice(-DELIVERED_KEEP)
    const now = this.now()
    for (const key of composed.jobs) {
      const wakes = (this.state.wakes[key] || []).filter((ts) => now - ts < CAP_WINDOW_MS)
      wakes.push(now)
      this.state.wakes[key] = wakes
    }
    for (const note of composed.notes) {
      if (note.session) this.state.sessionCapped[note.session] = true
      else this.state.capped[note.key] = true
    }
    if (composed.delivered) {
      const sessionWakes = (this.state.sessionWakes[session] || [])
        .filter((ts) => now - ts < CAP_WINDOW_MS)
      sessionWakes.push(now)
      this.state.sessionWakes[session] = sessionWakes
    }
    this.retry.delete(session)
    if (this.onDelivered && batch.length) this.onDelivered(batch)
  }

  _log(message) {
    logLine(this.logFile, message)
    this.log(message)
  }
}
