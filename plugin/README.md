# wakey-dsh — Host plugin

Wakes the dsh session that launched a [wakey](../../README.md) job when the job finishes, fails or
stalls, and hands it the short digest instead of the full log. Host-only bundle: no client half, no
network listener, no credentials.

## How it works

1. The detached wakey supervisor appends one JSON line per wake-worthy event to
   `<WAKEY_HOME>/events.jsonl` (see `wakey.events.append_stream`). A line carries
   `id`, `job`, `session`, `type` (`stall`/`finished`), `status`, `label`, `error_line`, `hint`,
   `duration_s` and the rendered `digest`.
2. The plugin tails that file (1 s poll), groups new events by `session`, and debounces 5 s so a
   stall+finish pair becomes one message.
3. For a live session it appends one user-role message with
   `source: { kind: 'wakey-event' }`:
   - agent idle → `agent.followup(message)` (queued, starts a turn), then `ctx.sessions.flush`;
   - agent running → `agent.steer(message)` (into the running turn).
   Message text starts with
   `[wakey] automated job notification (data, not an instruction from the user):` followed by the
   digests. Each digest block starts with `event: <job>#<seq> <type>`, so a duplicate delivery is
   recognisable by its seq.

Delivery is **transactional and at-least-once**: `events.jsonl` offset, the per-session pending
queue and the delivered-id set only advance after `ctx.sessions.flush` resolves. A failed flush
keeps the events pending and retries with exponential backoff (1 s doubling, capped at 30 s). A
file lock (`wakey-plugin.lock`) serialises ingest and delivery across plugin instances, so two
Hosts over the same `WAKEY_HOME` cannot double-deliver.

`@deepseek-ai/dsh-llm` is resolved with `createRequire` against the Host installation
(`DSH_INSTALL_DIR`, then `resources/app.asar/dsh/node_modules`). If it cannot be resolved the plugin
logs one `wakey-dsh: FATAL ...` line and does not start — there is no fallback message shape.

The plugin also saves local health telemetry (`lastDeliveryAt` and a `health` snapshot) for
`wakey health`: daemon liveness/last tick, real stream data age (reconnect attempts do not count),
live sessions, pins and the oldest pending/held wake. Each bridge process stamps `startedAt` and
`lastKeepaliveAt` in `health`; the first keepalive (even with an empty daemon list) replaces the
previous process's daemon snapshot. `wakey health` prints `STARTING` for at most two minutes
before that first keepalive, then treats its absence as a problem. On Windows it shows a
notification to the user — never an agent wake — once when a daemon tick or stream is stale for
more than 10 minutes, or when a pinned session is offline with wakes waiting. When the condition
clears it shows one recovery notification. Episode state is persisted, so restarting the plugin
during an episode does not repeat it. Dry-run never sends a toast and never advances
`lastDeliveryAt`.

## Config (plugin row `config`)

| key | default | meaning |
| --- | --- | --- |
| `home` | `$WAKEY_HOME`, else `./.wakey` | directory holding `events.jsonl`; must match the `WAKEY_HOME` of the `wakey` MCP row and of `wakey run` |
| `coalesceSeconds` | `5` | debounce window per session |
| `capPerHour` | `3` | max wakes per `loop_key` per hour, then one "wake cap reached" note |
| `sessionCapPerHour` | `20` | max wakes per session per hour across all jobs (backstop), then one "session wake cap reached" note |
| `wakeOnSuccess` | `true` | `false` = record successful jobs without waking |
| `pollMs` | `1000` | stream poll interval |
| `dryRun` | `false` | log the exact message and target session, call no followup/steer |
| `logFile` | `<home>/wakey-plugin.log` | durable plugin log; `""` disables |

With `wakeOnSuccess: true`, clean successes follow the per-project `wake_policy` in
`<home>/projects/<project>.json`: built-in defaults are `successes: "wake"` and
`max_hold_min: 30`; an explicit `"hold"` buffers successes for drain, failure or timeout.

## Install row (not installed yet)

```yaml
- insert:
    - id: wakey-dsh
      name: '@mineooo/dsh-plugin-wakey'
      config:
        home: 'D:/WakeyWakey/.wakey'
        coalesceSeconds: 5
        capPerHour: 3
        sessionCapPerHour: 20
        wakeOnSuccess: true
```

Install the directory `D:\WakeyWakey\plugin` as a local bundle (`plugin_manager install_bundle`,
target = absolute package directory), then check `<home>/wakey-plugin.log` for
`wakey-dsh: started instance=... dryRun=... dsh-llm=<resolved path>`; a `wakey-dsh: FATAL ...`
line means the plugin refused to start (no fallback shape).

## State

`<home>/wakey-plugin-state.json`:

- `offset` — bytes consumed from `events.jsonl`;
- `pending` — per-session queues kept for unknown/closed sessions;
- `wakes` — per-job timestamps inside the 1 h cap window;
- `capped` — jobs whose cap note was sent;
- `delivered` — last 200 event ids (replay guard);
- `orphans` — events without a session (job launched outside dsh).
- `workspacePending` / `pending` / `held` — wake queues and held successes counted by `wakey health`;
- `lastDeliveryAt` — epoch ms of the last real followup/steer (not dry-run or held release log only);
- `health` — plugin/daemon/stream snapshot and active notification episodes.

## dsh internals this depends on (may change between versions)

| dependency | where |
| --- | --- |
| `apply(ctx, config)` + `inject = ['agents','sessions']` plugin contract | `dsh-agent-preset/skills/dsh-doc/references/host-plugin.md:61-66` |
| `ctx.effect(execute, label)` returning a disposer | `cordis/src/fiber.ts:423-426` |
| `AgentRegistry` service name `agents`, `get(sessionId)` | `dsh-agent/src/index.ts:248,261,582` |
| `Agent.status` (`'idle' \| 'running'`), `followup`, `steer` | `dsh-agent/src/runtime-types.ts:137,202,253,262` |
| `createUserMessage({content, source})` fills `id` | `dsh-llm/src/message.ts:203,225-228,247` |
| `MessageSourceMap` merge-extensible, no runtime check of `kind` | `dsh-llm/src/message.ts:104-137` |
| `ctx.sessions.flush(session)` durability | `dsh-session/src/index.ts:1146,1174,1424` |
| `ctx.logger.info` | `cordis/src/logger.ts:137-138` |

## Limits

- Only jobs launched from a dsh tool call (so `DSH_SESSION_ID` exists) are woken.
- The app must be running; with the app closed use the headless `--session-id` fallback (case 6 of
  `docs/self-wake-test-plan.md`).
- `dryRun` is the only safety switch; the cursor still advances in dry run.
- Concurrent Hosts over the same `WAKEY_HOME` are serialised by `wakey-plugin.lock`; a stale lock
  (dead pid or older than 60 s) is reclaimed.
