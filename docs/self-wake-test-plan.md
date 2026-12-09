# Self-wake test plan (WakeyWakey wakes its own parent agent)

Status: **plugin built, unit-tested, installed; `dryRun: false` set 2026-12-09 12:25, effective on the
next Host restart; plan not executed.** The
experiments below must pass before WakeyWakey may steer a real session.

Goal: a supervised job's event makes an *idle* dsh session start a new turn carrying the
digest, without the agent polling, without a watcher subagent, and without losing or duplicating
events. Mode B (watcher subagent) is dead: the wake must come from outside the model.

Terminology: **event** = a wakey `finished`/`stall`/`timeout` event (state under
`WAKEY_HOME`). **wake** = the external trigger that appends a digest message into a dsh session
and starts a turn. **session** = the dsh session whose job launched the event.

## Wake channel (decided by the Step-4 probe, 2026-12-09)

| Channel | Verdict | How |
| --- | --- | --- |
| Plugin in the desktop profile (`agent.followup`) | **production channel: built, unit-tested, not yet executed end-to-end** | Host-process bundle `WakeyWakey/plugin` (`@mineooo/dsh-plugin-wakey`); tails `<WAKEY_HOME>/events.jsonl`, routes by `DSH_SESSION_ID` recorded at launch, calls `agent.followup(createUserMessage({... source:{kind:'wakey-event'}}))` when idle and `agent.steer(...)` when busy, then `ctx.sessions.flush` |
| Host HTTP API, `POST /api/session/prompt` | **probe only, not shipped** | mint an owner cookie `dsh-auth-<b64url(sha256(authority))>` from the `client-connection/browser-session` secret in `~/.dsh/.credentials.yaml`, then POST `{type:'client-request', method:'session/prompt', payload:{args:{request:{requestId, sessionId, mode:'queue', content:[{type:'text',text}]}}}}`; rejected for the product because it needs the credential file and is version-fragile |
| MCP notification (`notifications/*`) | does not work | dsh registers only cancelled/progress + tools/list_changed; the rest is dropped |
| `dsh --profile headless --session-id` | **fallback for case 6** (app closed, write lease free) | resumes the same session with `--session-id`; refused only while the desktop app holds the lease, so it cannot wake a live session |
| `dsh-schedule` task into an existing session | works in-app | `agent.followup` via the `schedule/resolve-agent` waterfall; only as an in-app scheduler |

Probe evidence (`D:\WakeyWakey-probes\wake-probe.mjs`, node, detached via `Start-Process`):
armed `2026-12-09T03:01:30.112Z` (`12:01:30` local), posted `03:02:30.171Z` status 200
`{"ok":true,"value":{"accepted":true}}`, and the idle session started a new turn whose user
message was exactly `WAKE-PROBE 12:02:30` — no polling, no subagent, no user typing.

Consequence for the architecture (revised by the user after the probe): the deliverable is the
**plugin** (`WakeyWakey/plugin`), a Host-process bundle that calls `agent.followup`/`agent.steer`
directly. The Host HTTP API stays a probe: minting the owner cookie needs
`~/.dsh/.credentials.yaml`, the endpoint is version-fragile, and the Host listens on `0.0.0.0`
(any same-user process is an owner), so it must never ship. The plugin has no listener, reads no
credentials, and is the same trust boundary as any other Host plugin.


---

## Case 1 — parent idle, one job fails → new turn with the digest

Setup:
- repo at `D:\WakeyWakey`, `WAKEY_HOME=D:\WakeyWakey-probes\.wakey-test`, one job:
  `wakey run --name c1 --stall-min 5 -- python -c "raise SystemExit(1)"`.
- Session idle (turn ended). Nothing polls.
- Record: job `finished` event timestamp (`events.jsonl`), the moment the wake message is
  appended (Host log line / transcript timestamp), first assistant token of the new turn.

Pass criterion:
- exactly one new turn, its user message contains the job id, `status: failed`, the label/hint,
  and is < 600 chars;
- event-to-turn latency ≤ 5 s (stretch: ≤ 1 s);
- the digest in the transcript equals `wakey digest <job>` (compare text);
- no `job.log` content beyond the digest's 20-line tail.

Log: `event_ts`, `wake_ts`, `first_token_ts`, delta, digest text, transcript turn index.

## Case 2 — parent busy mid-turn when the event arrives

Setup: start a job that finishes in ~5 s; immediately start a long parent work item (e.g. a
30 s tool call sequence). Event arrives mid-turn.

Pass criterion:
- the event is **not lost** and **not injected mid-tool-call**: no new user message between a
  tool call and its result, no interleaved partial turn;
- the digest arrives as a queued/steered message that the agent sees at the next step boundary
  or at turn end, and the parent's turn is not aborted;
- after delivery, the event is marked delivered exactly once for that consumer.

Log: parent turn start/end, every tool call start/end, the wake-append time, the step at which
the digest appears, whether any tool call was cancelled.

## Case 3 — several events close together → one wake, no storm

Setup: launch 3 jobs that fail within ~2 s of each other (same `WAKEY_HOME`).

Pass criterion:
- ≤ 2 new turns (target: 1) carrying all 3 digests, or 1 turn carrying 1 digest and 1 combined
  wake with the rest within a single coalescing window (default 5 s, configurable);
- no turn per event; no duplicate digest in one message; total wake text < 1800 chars;
- message ordering deterministic (sorted by event seq).

Log: each event ts, wake ts, wake message bodies, turn count, coalescing window value.

## Case 4 — success event: wake or record only

Setup: `wakey run ... -- python -c "print('ok')"` with `wake_on_success=false`, then again with
`wake_on_success=true`.

Pass criterion:
- `false`: no new turn; the event is recorded and `list_jobs`/`job_digest` show it. Zero tokens
  spent while idle.
- `true`: exactly one wake, message starts with `status: success`, and its hint is the success
  hint (no fake error).

Log: config value, event ts, turn count (must be 0 / 1), digest text in the true case.

## Case 5 — user message at the same moment as the event

Setup: the user sends a message to the idle session in the same ~2 s window as the event.

Pass criterion:
- the session ends up with both contents and no lost text: either one turn containing the user
  message plus the digest, or two turns in a deterministic order;
- no duplicated user message, no dropped wake, no two turns racing on one turn slot;
- if the wake is dropped because a turn is already running and the wake has no queue, that is a
  FAIL.

Log: exact append order (ms), turn boundaries, both message bodies in the transcript.

## Case 6 — desktop app closed or session gone

Setup: (a) kill the desktop app before the job finishes; (b) finish a job after its session was
archived/deleted; (c) start the app again and open the session.

Pass criterion:
- the event stays in `WAKEY_HOME` (durable), no crash, no partial digest;
- on the next app start / session open, the pending event is delivered once (case 6a/6c), or
  clearly reported as undeliverable (case 6b);
- **fallback path (app closed, write lease free):** `dsh --profile headless --session-id <session>`
  resumes that session and can be handed the pending digest (exit 0, one turn, no second live
  writer); while the app is open the same command must fail fast with `SessionAlreadyOwnedError`;
- nothing wakes a *different* session and no data is attributed to the wrong job.

Log: event ts, app stop/start ts, delivery ts, the plugin's `pending` map in
`wakey-plugin-state.json`, headless exit status and transcript.

## Case 7 — wake loop guard

Setup: a job that fails in < 1 s; the agent (or a script) reruns it after each wake. Cap = 3
wakes per job per hour (plugin config `capPerHour`, default 3).

Pass criterion:
- exactly 3 wakes for that job id in the first hour, then suppression with a single
  `wake cap reached for <job>` note (not silence forever);
- a *different* job id is unaffected; the counter resets by window, not by app restart;
- the transcript shows no runaway turns and no crash.

Log: wake timestamps, cap config, cap note, `wakes`/`capped` maps across restart.

Batch A note (2026-12-09): this case was driven with hand-written lines appended to
`events.jsonl`, because the supervisor emits exactly one `finished` event per job id. The cap
logic and its note were therefore verified against synthetic stream records, not end-to-end.
A real rerun-on-each-wake loop creates a *new* job id every time, so a per-job cap never trips
— that gap goes to the Batch B decision list (candidate: cap keyed by session, or by job family).

### Lesson: a "must not wake" assertion needs an external end signal
Silence alone cannot distinguish "suppressed by the cap" from "watcher stuck / bridge dead".
Every negative case must end by a signal that is independent of the mechanism under test:
- a timed control job launched before the silence window whose own wake ends the wait
  (e.g. a 2-minute success job while `wakeOnSuccess: true`), or
- an explicit operator message when no automated signal is available.

Batch A's `#1006` silence check ran 15 minutes with no control job; it was accepted only
because `plugin-state.json` showed `capped: {j-fake-7: true}`, `seq_journal` intact and the
poll offset advanced. Record the end signal in every case log.


## Case 8 — two sessions open

Setup: session A launches job X; session B is open and idle. Event for X arrives.

Pass criterion:
- the wake goes only to A, exactly once; B's transcript unchanged;
- B can still see job X via `wakey jobs` (read-only), but never receives its wake;
- the plugin keeps a pending queue per session and skips already-delivered event ids, so B's
  unrelated session state cannot consume A's event.

Log: session ids, wake destination, both transcripts.

## Case 9 — security and redaction

Setup: (a) an unrelated local process that does not know the session token tries to wake the
session; (b) a job fails with `HF_TOKEN=...`, `AWS_SECRET_ACCESS_KEY=...`, a `Bearer` header and
a password inside the log tail.

Pass criterion:
- (a) unauthorized wake is refused (401/403 or equivalent) and logged; only processes that can
  read the Host's token/port may wake, and that token is not world-readable;
- (b) the digest contains no secret: no `Bearer`, no `HF_TOKEN=` value, no `AWS_SECRET`, no
  `password=` value; job id, command line and log tail all pass through `redact()`;
- waking never rewrites history: the message is appended, never replaces a prior turn.

Log: attempted request + status, file ACLs on the token, digest text, redaction test output.

---

## Cross-case observability

Each run writes `D:\WakeyWakey-probes\.wakey-test\probes.jsonl` lines:
`{"case": 1, "job": "...", "event_ts": "...", "wake_ts": "...", "turn": N, "chars": N, "result": "pass|fail", "notes": "..."}`.
Each case gets one transcript excerpt saved to `D:\WakeyWakey-probes\excerpt-case<N>.md` (only the
wake message and the next assistant step, not the whole log).

## Preconditions / risks that would invalidate results

- anything below still polling (a `sleep` loop, a `wakey jobs` poll) invalidates cases 1 and 9;
- the wake channel must be the plugin (`@mineooo/dsh-plugin-wakey`); the Host HTTP probe channel is
  retired and a subagent notice is not a valid substitute;
- the plugin row must be active in the desktop profile and the app restarted if the row reports
  `restart-required` (an HMR apply is not proof of a fresh module generation);
- `WAKEY_HOME` must be identical in three places: the `wakey` MCP row env, the shell that runs
  `wakey run`, and the plugin row's `home` config — otherwise the plugin tails a file nobody writes;
- `wakey run` must be launched from a dsh tool call so `DSH_SESSION_ID` is in its environment; a job
  launched outside dsh has `session: ""` and is skipped by the plugin (MCP `wait_for_event` still
  serves it);
- desktop app must stay open except in case 6, where the headless resume fallback applies;
- no product code reads `~/.dsh/.credentials.yaml`; the plugin opens no socket and holds no secret;
- `dryRun` is implemented and must stay `true` until case 1 passes; in dry run the plugin logs the
  exact message and target (`dry-run: would steer <session> [<job>#<seq>, ...]`) and still advances
  the cursor, so a real run needs `dryRun: false` in `plugin/cordis.patch.yml` plus a Host restart;
- delivery is at-least-once: a wake message is acknowledged only after `ctx.sessions.flush` resolves,
  so a duplicate is possible and is recognisable by the `event: <job>#<seq>` line;
- before the real run, decide whether to reset `<WAKEY_HOME>/wakey-plugin-state.json` (`delivered`,
  `wakes`, `capped`) — it is persistent by design, and old ids/cap windows would otherwise carry
  into the results.
