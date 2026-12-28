/**
 * wakey-dsh: Host half of WakeyWakey.
 *
 * Tails <WAKEY_HOME>/events.jsonl and appends one user-role message to the dsh
 * session that launched each job (the same delivery path a subagent notice
 * takes). Idle session -> followup (queued, starts a turn); busy -> steer.
 *
 * Host-only bundle: no client half, no network listener, no credentials.
 * If @deepseek-ai/dsh-llm cannot be resolved from the Host installation the
 * plugin refuses to start: there is no fallback message shape.
 */
import path from 'node:path'
import fs from 'node:fs'
import os from 'node:os'
import { randomUUID } from 'node:crypto'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

import { WakeyBridge, logLine } from './wakey-bridge.js'
import { RemoteStreams } from './remotes.js'
import { showWindowsToast } from './notify.js'

export const name = 'wakey-dsh'
export const inject = ['agents', 'sessions']

const DEFAULT_COALESCE_SECONDS = 5
const DEFAULT_CAP_PER_HOUR = 3
const INSTANCE = randomUUID().slice(0, 8)

function candidateDshRoots() {
  const roots = []
  if (process.env.DSH_INSTALL_DIR) roots.push(process.env.DSH_INSTALL_DIR)
  if (process.resourcesPath) {
    roots.push(path.join(process.resourcesPath, 'app.asar', 'dsh', 'node_modules',
      '@deepseek-ai', 'dsh'))
  }
  roots.push(path.join(path.dirname(process.execPath), 'resources', 'app.asar', 'dsh',
    'node_modules', '@deepseek-ai', 'dsh'))
  return [...new Set(roots)]
}

async function resolveLlm() {
  const failures = []
  for (const root of candidateDshRoots()) {
    try {
      const hostRequire = createRequire(path.join(root, 'index.js'))
      const entry = hostRequire.resolve('@deepseek-ai/dsh-llm')
      const mod = await import(pathToFileURL(entry).href)
      if (typeof mod.createUserMessage !== 'function') {
        throw new Error('dsh-llm resolved but exports no createUserMessage')
      }
      return { mod, entry }
    } catch (err) {
      failures.push(`${root} -> ${err.message}`)
    }
  }
  throw new Error('cannot resolve @deepseek-ai/dsh-llm from the Host installation; refusing to '
    + `start (tried: ${failures.join(' | ')})`)
}

export function apply(ctx, config = {}) {
  const home = config.home || process.env.WAKEY_HOME || path.join(process.cwd(), '.wakey')
  const hostId = config.hostId
    || `${os.hostname().replace(/[^A-Za-z0-9_.-]/g, '_')}-${process.pid}-${INSTANCE}`
  const logFile = config.logFile === '' ? null : (config.logFile || path.join(home, 'wakey-plugin.log'))
  const log = (message) => {
    try {
      ctx.logger.info(message)
    } catch {
      // logging must never break delivery
    }
  }

  const bridge = new WakeyBridge({
    home,
    getAgent: (sessionId) => ctx.agents.get(sessionId),
    listSessions: () => ctx.sessions.list()
      .map((session) => ({ id: session.id, cwd: session.header && session.header.cwd })),
    // Until RemoteStreams exists this host has not won a stream lease.
    getStreamHealth: () => streams ? streams.health() : null,
    hostId,
    hostStaleMs: config.hostStaleMs,
    notify: (note) => showWindowsToast(note),
    wakeOnSuccess: config.wakeOnSuccess !== false,
    coalesceSeconds: config.coalesceSeconds ?? DEFAULT_COALESCE_SECONDS,
    capPerHour: config.capPerHour ?? DEFAULT_CAP_PER_HOUR,
    sessionCapPerHour: config.sessionCapPerHour ?? 20,
    pollMs: config.pollMs ?? 1000,
    dryRun: config.dryRun === true,
    logFile,
    log,
    afterFollowup: (agent) => ctx.sessions.flush(agent.session),
  })

  let streams = null
  let remotesTimer = null
  const remotesPollSeconds = config.remotesPollSeconds ?? 5
  const loadRemotes = () => {
    try {
      const data = JSON.parse(fs.readFileSync(path.join(home, 'remotes.json'), 'utf8'))
      const list = data && typeof data === 'object' ? data.remotes : null
      return list && typeof list === 'object' ? list : {}
    } catch {
      return {}
    }
  }

  ctx.effect(() => {
    let stopped = false
    const boot = async () => {
      try {
        const { mod, entry } = await resolveLlm()
        if (stopped) return
        bridge.setMessageFactory(({ text, session }) => mod.createUserMessage({
          content: [{ type: 'text', text }],
          source: { kind: 'wakey-event', session },
        }))
        bridge.start()
        const remotes = loadRemotes()
        streams = new RemoteStreams({
          home,
          remotes,
          hostId,
          leaseTtlMs: config.streamLeaseTtlMs,
          electionMs: config.streamElectionMs,
          clientHost: os.hostname(),
          onEvent: (event) => bridge.ingest(event),
          onKeepalive: (remote, event) => bridge.observeKeepalive(remote, event),
          onDelivered: (batch) => streams?.acknowledge(batch),
          log: (message) => logLine(logFile, message),
        })
        bridge.onDelivered = (batch) => streams?.acknowledge(batch)
        streams.start()
        // remotes.json is written by `wakey install --remote` while dsh runs.
        // Re-read it instead of restarting dsh.
        remotesTimer = setInterval(() => {
          if (stopped) return
          try {
            streams.sync(loadRemotes())
          } catch {
            // a half-written file is retried next tick
          }
        }, remotesPollSeconds * 1000)
        remotesTimer.unref?.()
        const line = `wakey-dsh: started instance=${INSTANCE} pid=${process.pid} `
          + `dryRun=${bridge.dryRun} stream=${bridge.streamPath} capPerHour=${bridge.capPerHour} sessionCapPerHour=${bridge.sessionCapPerHour} `
          + `coalesceMs=${bridge.coalesceMs} wakeOnSuccess=${bridge.wakeOnSuccess} dsh-llm=${entry} remotes=${Object.keys(remotes).length}`
        logLine(logFile, line)
        log(line)
      } catch (err) {
        // Refuse to start: no fallback message shape, no bridge, one clear error.
        const line = `wakey-dsh: FATAL ${err.message}`
        logLine(logFile, line)
        try {
          ctx.logger.error(line)
        } catch {
          // the log file line above is the durable copy
        }
      }
    }
    boot()
    return () => {
      stopped = true
      if (remotesTimer) clearInterval(remotesTimer)
      streams?.stop()
      bridge.stop()
    }
  }, 'wakey-dsh.start()')
}
