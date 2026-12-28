/**
 * Local health checks for the DSH bridge.
 *
 * These checks only produce laptop notifications. They never append to the
 * wake event stream and never message an agent session.
 */

export const HEALTH_STALE_MS = 10 * 60 * 1000
export const RECONNECT_UNHEALTHY = 2

export function formatAge(ms) {
  if (!Number.isFinite(ms)) return 'unknown'
  const total = Math.max(0, Math.ceil(ms / 1000))
  if (total < 60) return `${total}s`
  const minutes = Math.floor(total / 60)
  if (minutes < 60) return `${minutes}m${total % 60 ? `${total % 60}s` : ''}`
  const hours = Math.floor(minutes / 60)
  return `${hours}h${minutes % 60 ? `${minutes % 60}m` : ''}`
}

function pinSession(value) {
  if (typeof value === 'string') return value.trim()
  return value && typeof value === 'object' && typeof value.session === 'string'
    ? value.session.trim() : ''
}

/**
 * Planned stops for projects with no registered route are deliberately
 * retired, not unhealthy. Keep this key set separate from issues so closing
 * an old episode for that state is silent (retirement is not a recovery).
 */
export function ignoredDaemonKeys(state, pins = {}) {
  const ignored = new Set()
  const health = state && state.health && typeof state.health === 'object' ? state.health : {}
  const daemons = health.daemons && typeof health.daemons === 'object' ? health.daemons : {}
  for (const [project, daemon] of Object.entries(daemons)) {
    if (!daemon || typeof daemon !== 'object') continue
    const stopped = String(daemon.status ?? '').trim().toLowerCase() === 'stopped'
    if (stopped && !pinSession(pins && pins[project])) ignored.add(`daemon:${project}`)
  }
  return ignored
}

/**
 * Derive the three notification conditions from persisted plugin telemetry.
 * The returned map is keyed by stable episode identity.
 */
export function evaluateHealthIssues(state, { pins = {}, now = Date.now(), staleMs = HEALTH_STALE_MS } = {}) {
  const issues = {}
  const health = state && state.health && typeof state.health === 'object' ? state.health : {}
  const daemons = health.daemons && typeof health.daemons === 'object' ? health.daemons : {}
  const ignored = ignoredDaemonKeys(state, pins)
  for (const [project, daemon] of Object.entries(daemons)) {
    if (!daemon || typeof daemon !== 'object') continue
    if (ignored.has(`daemon:${project}`)) continue
    const last = Number(daemon.last_tick_at)
    const age = Number.isFinite(last) ? Math.max(0, now - last) : Infinity
    if (age <= staleMs) continue
    issues[`daemon:${project}`] = {
      kind: 'daemon', project,
      title: 'WakeyWakey health',
      body: `daemon ${project} tick is stale: last tick ${formatAge(age)} ago`,
      recovery: `daemon ${project} recovered: tick is fresh again`,
    }
  }
  const streams = health.streams && typeof health.streams === 'object' ? health.streams : {}
  for (const [remote, stream] of Object.entries(streams)) {
    if (!stream || typeof stream !== 'object') continue
    if (stream.stable === true) continue
    const reconnects = Number(stream.reconnects)
    const unstable = stream.unhealthy === true
      || (Number.isFinite(reconnects) && reconnects >= RECONNECT_UNHEALTHY)
    const since = Number(stream.unstable_since)
    if (Number.isFinite(since) && since > 0) {
      const downAge = Number.isFinite(since) && since > 0
        ? Math.max(0, now - since) : Infinity
      if (downAge > staleMs) {
        const why = unstable
          ? `is unhealthy: ${Number.isFinite(reconnects) ? reconnects : 'repeated'} reconnect(s)`
          : `has no stable stream for ${formatAge(downAge)}`
        issues[`stream:${remote}`] = {
          kind: 'stream', remote,
          title: 'WakeyWakey health',
          body: `stream ${remote} ${why}`
            + (unstable ? `, no stable stream for ${formatAge(downAge)}` : ''),
          recovery: `stream ${remote} recovered: stable connection again`,
        }
      }
      // New telemetry replaces the old "any bytes" freshness rule: a noisy
      // stream that keeps reconnecting is unhealthy even if lines arrived.
      continue
    }
    const last = Number(stream.last_line_at)
    const age = Number.isFinite(last) ? Math.max(0, now - last) : Infinity
    if (age <= staleMs) continue
    issues[`stream:${remote}`] = {
      kind: 'stream', remote,
      title: 'WakeyWakey health',
      body: `stream ${remote} is stale: no data for ${formatAge(age)}`,
      recovery: `stream ${remote} recovered: data is flowing again`,
    }
  }
  const live = new Set((Array.isArray(state && state.liveSessions) ? state.liveSessions : [])
    .filter((session) => session && typeof session.id === 'string')
    .map((session) => session.id))
  for (const [project, value] of Object.entries(pins || {})) {
    const session = pinSession(value)
    if (!session || live.has(session)) continue
    const queued = (state && state.pending && Array.isArray(state.pending[session])
      ? state.pending[session].length : 0)
      + (Array.isArray(state && state.workspacePending) ? state.workspacePending : [])
        .filter((event) => event && event.project === project).length
    if (queued === 0) continue
    issues[`pending:${project}`] = {
      kind: 'pending', project, session, count: queued,
      title: 'WakeyWakey health',
      body: `${queued} wake(s) for ${project} pending: pinned session ${session} is not live`,
      recovery: `pending wakes for ${project} recovered: pinned session is live or the backlog is clear`,
    }
  }
  return issues
}

/**
 * Persist one episode per condition. Return the active notice when an episode
 * opens and one recovery notice when it closes; all other ticks return none.
 */
export function reconcileHealthEpisodes(state, issues, now = Date.now(), { ignored = new Set() } = {}) {
  if (!state.health || typeof state.health !== 'object') state.health = {}
  const health = state.health
  if (!health.episodes || typeof health.episodes !== 'object' || Array.isArray(health.episodes)) {
    health.episodes = {}
  }
  const episodes = health.episodes
  const notifications = []
  for (const [key, issue] of Object.entries(issues || {})) {
    if (episodes[key]) continue
    episodes[key] = {
      since: now, kind: issue.kind, project: issue.project || '',
      remote: issue.remote || '', session: issue.session || '', recovery: issue.recovery || '',
    }
    notifications.push({ key, active: true, title: issue.title, body: issue.body })
  }
  for (const key of Object.keys(episodes)) {
    if (issues && issues[key]) continue
    const episode = episodes[key]
    delete episodes[key]
    if (ignored && ignored.has(key)) continue
    notifications.push({
      key, active: false, title: 'WakeyWakey health recovered',
      body: episode.recovery || `${episode.kind || 'condition'} recovered`,
    })
  }
  return notifications
}
