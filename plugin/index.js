/**
 * wakey-dsh: Host half of WakeyWakey.
 *
 * Tails <WAKEY_HOME>/events.jsonl and appends one user-role message to the dsh
 * session that launched each job, so the agent is woken by the Host itself
 * (the same path a subagent settlement notice takes) instead of polling with
 * sleep+tail. Idle session -> followup (queued, starts a turn); busy session ->
 * steer (into the running turn).
 *
 * Host-only bundle: no client half, no network listener, no credentials.
 */
import path from 'node:path'

import { WakeyBridge } from './wakey-bridge.js'

export const name = 'wakey-dsh'
export const inject = ['agents', 'sessions']

const DEFAULT_COALESCE_SECONDS = 5
const DEFAULT_CAP_PER_HOUR = 3

export function apply(ctx, config = {}) {
  const home = config.home || process.env.WAKEY_HOME
    || path.join(process.cwd(), '.wakey')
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
    wakeOnSuccess: config.wakeOnSuccess !== false,
    coalesceSeconds: config.coalesceSeconds ?? DEFAULT_COALESCE_SECONDS,
    capPerHour: config.capPerHour ?? DEFAULT_CAP_PER_HOUR,
    pollMs: config.pollMs ?? 1000,
    log,
    afterFollowup: (agent) => ctx.sessions.flush(agent.session),
  })

  // Prefer the harness factory so the message carries the canonical shape
  // (generated id, frozen payload). Falls back to the local shape if the
  // package is not resolvable from the bundle location.
  import('@deepseek-ai/dsh-llm').then((llm) => {
    if (typeof llm.createUserMessage === 'function') {
      bridge.setMessageFactory(({ text, session }) => llm.createUserMessage({
        content: [{ type: 'text', text }],
        source: { kind: 'wakey-event', session },
      }))
    }
  }).catch(() => {
    log('wakey-dsh: @deepseek-ai/dsh-llm not resolvable; using the built-in message shape')
  })

  ctx.effect(() => {
    bridge.start()
    log(`wakey-dsh: watching ${bridge.streamPath}`)
    return () => bridge.stop()
  }, 'wakey-dsh.watch()')
}
