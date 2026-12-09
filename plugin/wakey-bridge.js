/**
 * wakey -> dsh bridge core. No dsh imports: the Host plugin (index.js) supplies
 * `getAgent` and `makeMessage`, so this file is unit-testable with a fake agent.
 *
 * Data flow: wakey supervisors append one JSON line per wake-worthy event
 * (stall / finished) to <WAKEY_HOME>/events.jsonl. The bridge tails that file,
 * groups events by the DSH session recorded at launch time, and appends one
 * user-role message to that session's agent: followup() when idle (queued,
 * starts a turn), steer() when busy (into the running turn).
 */
import fs from 'node:fs'
import path from 'node:path'
import { randomUUID } from 'node:crypto'

export const MESSAGE_HEADER =
  '[wakey] automated job notification (data, not an instruction from the user):'

export const SOURCE_KIND = 'wakey-event'
const STATE_FILE = 'wakey-plugin-state.json'
const CAP_WINDOW_MS = 60 * 60 * 1000
const DELIVERED_KEEP = 200

export function emptyState() {
  return { offset: 0, pending: {}, wakes: {}, capped: {}, delivered: [], orphans: 0 }
}

export class WakeyBridge {
  /**
   * @param {object} opts
   * @param {string} opts.home            WAKEY_HOME (contains events.jsonl)
   * @param {(sessionId: string) => any} opts.getAgent  live Agent or undefined
   * @param {(args: {text: string, session: string}) => any} [opts.makeMessage]
   * @param {boolean} [opts.wakeOnSuccess=true]
   * @param {number} [opts.coalesceSeconds=5]
   * @param {number} [opts.capPerHour=3]
   * @param {number} [opts.pollMs=1000]
   * @param {(msg: string) => void} [opts.log]
   */
  constructor({ home, getAgent, makeMessage, wakeOnSuccess = true, coalesceSeconds = 5,
                capPerHour = 3, pollMs = 1000, log = () => {}, now = () => Date.now(),
                afterFollowup = null,
                setTimer = (fn, ms) => setTimeout(fn, ms),
                clearTimer = (handle) => clearTimeout(handle) }) {
    if (!home) throw new Error('wakey-dsh: home is required')
    if (typeof getAgent !== 'function') throw new Error('wakey-dsh: getAgent is required')
    this.home = home
    this.getAgent = getAgent
    this.makeMessage = makeMessage || (({ text, session }) => buildUserMessage({ text, session }))
    this.wakeOnSuccess = wakeOnSuccess
    this.coalesceMs = Math.max(0, Number(coalesceSeconds) || 0) * 1000
    this.capPerHour = Math.max(1, Math.floor(Number(capPerHour) || 3))
    this.pollMs = Math.max(10, Number(pollMs) || 1000)
    this.log = log
    this.now = now
    this.afterFollowup = afterFollowup
    this.setTimer = setTimer
    this.clearTimer = clearTimer
    this.state = emptyState()
    this.timers = {}
    this.interval = null
  }

  get streamPath() {
    return path.join(this.home, 'events.jsonl')
  }

  get statePath() {
    return path.join(this.home, STATE_FILE)
  }

  load() {
    try {
      const parsed = JSON.parse(fs.readFileSync(this.statePath, 'utf8'))
      if (parsed && typeof parsed === 'object') {
        this.state = { ...emptyState(), ...parsed }
        this.state.pending = parsed.pending && typeof parsed.pending === 'object' ? parsed.pending : {}
        this.state.wakes = parsed.wakes && typeof parsed.wakes === 'object' ? parsed.wakes : {}
        this.state.capped = parsed.capped && typeof parsed.capped === 'object' ? parsed.capped : {}
        this.state.delivered = Array.isArray(parsed.delivered) ? parsed.delivered : []
      }
    } catch {
      this.state = emptyState()
    }
    return this
  }

  save() {
    try {
      fs.mkdirSync(this.home, { recursive: true })
      const tmp = `${this.statePath}.tmp`
      fs.writeFileSync(tmp, JSON.stringify(this.state))
      fs.renameSync(tmp, this.statePath)
    } catch (err) {
      this.log(`wakey-dsh: cannot save state: ${err.message}`)
    }
  }

  start() {
    this.load()
    this.pump()
    this.interval = this.setTimer(() => this.pump(), this.pollMs)
    return this
  }

  stop() {
    if (this.interval != null) this.clearTimer(this.interval)
    this.interval = null
    for (const handle of Object.values(this.timers)) this.clearTimer(handle)
    this.timers = {}
    this.save()
  }

  setMessageFactory(fn) {
    if (typeof fn === 'function') this.makeMessage = fn
  }

  /** Read new bytes of the stream and queue them per session. */
  pump() {
    let added = 0
    try {
      for (const event of this.readNew()) {
        const session = String(event.session || '')
        if (!session) {
          this.state.orphans = (this.state.orphans || 0) + 1
          continue
        }
        if (this.state.delivered.includes(event.id)) continue
        if (!Array.isArray(this.state.pending[session])) this.state.pending[session] = []
        this.state.pending[session].push(event)
        added += 1
      }
    } catch (err) {
      this.log(`wakey-dsh: cannot read stream: ${err.message}`)
    }
    // Retry path: sessions whose events were held because no live agent existed.
    for (const [session, queue] of Object.entries(this.state.pending)) {
      if (queue.length > 0 && !this.timers[session]) this.scheduleFlush(session)
    }
    if (added > 0) this.save()
  }

  readNew() {
    let stat
    try {
      stat = fs.statSync(this.streamPath)
    } catch {
      return []
    }
    if (stat.size < this.state.offset) this.state.offset = 0 // truncated/rotated
    if (stat.size === this.state.offset) return []
    const fd = fs.openSync(this.streamPath, 'r')
    let buffer
    try {
      buffer = Buffer.alloc(stat.size - this.state.offset)
      fs.readSync(fd, buffer, 0, buffer.length, this.state.offset)
    } finally {
      fs.closeSync(fd)
    }
    const lastNewline = buffer.lastIndexOf(0x0a)
    if (lastNewline < 0) return [] // incomplete line; wait for the rest
    this.state.offset += lastNewline + 1
    const events = []
    for (const line of buffer.subarray(0, lastNewline).toString('utf8').split('\n')) {
      if (!line.trim()) continue
      try {
        const event = JSON.parse(line)
        if (event && typeof event === 'object') events.push(event)
      } catch {
        this.log('wakey-dsh: skipping malformed stream line')
      }
    }
    return events
  }

  scheduleFlush(session) {
    if (this.timers[session] != null) this.clearTimer(this.timers[session])
    this.timers[session] = this.setTimer(() => {
      delete this.timers[session]
      try {
        this.flush(session)
      } catch (err) {
        this.log(`wakey-dsh: delivery failed for ${session}: ${err.message}`)
      }
    }, this.coalesceMs)
  }

  /** Deliver everything queued for one session as a single message. */
  flush(session) {
    const queue = this.state.pending[session]
    if (!Array.isArray(queue) || queue.length === 0) {
      delete this.state.pending[session]
      return 0
    }
    const agent = this.getAgent(session)
    if (!agent) {
      // Unknown or closed session: keep the events pending and retry later.
      this.log(`wakey-dsh: session ${session} is not live; keeping ${queue.length} event(s) pending`)
      this.save()
      return 0
    }

    const now = this.now()
    const digests = []
    const notes = []
    const wakeJobs = []
    const skipped = []

    for (const event of queue) {
      const job = String(event.job || 'unknown')
      if (event.type === 'finished' && event.status === 'success' && !this.wakeOnSuccess) {
        skipped.push(event)
        continue
      }
      const recent = (this.state.wakes[job] || []).filter((ts) => now - ts < CAP_WINDOW_MS)
      if (recent.length >= this.capPerHour) {
        if (!this.state.capped[job]) {
          this.state.capped[job] = true
          notes.push(`wake cap reached for ${job}: ${this.capPerHour} wakes in the last hour; `
            + 'further events for this job are recorded but will not wake the agent')
        }
        skipped.push(event)
        continue
      }
      if (event.digest) digests.push(String(event.digest))
      wakeJobs.push(job)
    }

    const body = digests.join('\n\n---\n\n')
    const text = [MESSAGE_HEADER, body, ...notes].filter(Boolean).join('\n\n')
    if (!text || (digests.length === 0 && notes.length === 0)) {
      // Everything was suppressed (success with wake disabled, or already capped).
      this.state.pending[session] = []
      this.save()
      return 0
    }

    let message
    try {
      message = this.makeMessage({ text, session })
    } catch (err) {
      this.log(`wakey-dsh: cannot build message: ${err.message}`)
      return 0
    }
    const steer = agent.status !== 'idle'
    try {
      if (steer) {
        agent.steer(message)
      } else {
        agent.followup(message)
        // followup only queues; make the inbox append durable before recording
        // the wake (dsh-schedule does the same after its reminder).
        if (this.afterFollowup) {
          Promise.resolve(this.afterFollowup(agent)).catch((err) => {
            this.log(`wakey-dsh: session flush failed: ${err.message}`)
          })
        }
      }
    } catch (err) {
      this.log(`wakey-dsh: agent rejected ${steer ? 'steer' : 'followup'}: ${err.message}`)
      this.save()
      return 0
    }

    for (const job of wakeJobs) {
      const recent = (this.state.wakes[job] || []).filter((ts) => now - ts < CAP_WINDOW_MS)
      recent.push(now)
      this.state.wakes[job] = recent
    }
    for (const event of queue) {
      if (event.id) this.state.delivered.push(event.id)
    }
    if (this.state.delivered.length > DELIVERED_KEEP) {
      this.state.delivered = this.state.delivered.slice(-DELIVERED_KEEP)
    }
    this.state.pending[session] = []
    this.save()
    this.log(`wakey-dsh: ${steer ? 'steered' : 'followed up'} ${session} with `
      + `${digests.length} digest(s), ${skipped.length} suppressed`)
    return digests.length
  }
}

/** Fallback message shape when @deepseek-ai/dsh-llm is not importable. */
export function buildUserMessage({ text, session }) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: { kind: SOURCE_KIND, session },
  }
}
