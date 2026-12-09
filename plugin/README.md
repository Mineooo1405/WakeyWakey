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
   digests, separated by `---`.

## Config (plugin row `config`)

| key | default | meaning |
| --- | --- | --- |
| `home` | `$WAKEY_HOME`, else `./.wakey` | directory holding `events.jsonl`; must match the `WAKEY_HOME` of the `wakey` MCP row and of `wakey run` |
| `coalesceSeconds` | `5` | debounce window per session |
| `capPerHour` | `3` | max wakes per job per hour, then one "wake cap reached" note |
| `wakeOnSuccess` | `true` | `false` = record successful jobs without waking |
| `pollMs` | `1000` | stream poll interval |

## Install row (not installed yet)

```yaml
- insert:
    - id: wakey-dsh
      name: '@mineooo/dsh-plugin-wakey'
      config:
        home: 'D:/WakeyWakey/.wakey'
        coalesceSeconds: 5
        capPerHour: 3
        wakeOnSuccess: true
```

Install the directory `D:\WakeyWakey\plugin` as a local bundle (`plugin_manager install_bundle`,
target = absolute package directory), then check the row's log for
`wakey-dsh: watching <path>`; the fallback line `@deepseek-ai/dsh-llm not resolvable` means the
message factory is the local shape instead of the harness factory.

## State

`<home>/wakey-plugin-state.json`:

- `offset` — bytes consumed from `events.jsonl`;
- `pending` — per-session queues kept for unknown/closed sessions;
- `wakes` — per-job timestamps inside the 1 h cap window;
- `capped` — jobs whose cap note was sent;
- `delivered` — last 200 event ids (replay guard);
- `orphans` — events without a session (job launched outside dsh).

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
- No `dry_run` flag yet.
- Two instances watching the same `WAKEY_HOME` would double-deliver (no cross-process state lock).
