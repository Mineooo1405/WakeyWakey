# Self-wake test plan (WakeyWakey wakes its own parent agent)

Status: **plan only, not executed.** Written 2026-12-09. Product code not started; this file
defines the experiments that must pass before WakeyWakey may steer a real session.

Goal: a supervised job's event makes an *idle* dsh session start a new turn carrying the
digest, without the agent polling, without a watcher subagent, and without losing or duplicating
events. Mode B (watcher subagent) is dead: the wake must come from outside the model.

Terminology: **event** = a wakey `finished`/`stall`/`timeout` event (state under
`WAKEY_HOME`). **wake** = the external trigger that appends a digest message into a dsh session
and starts a turn. **session** = the dsh session whose job launched the event.

## Wake channel (decided by the Step-4 probe, 2026-12-09)

| Channel | Verdict | How |
| --- | --- | --- |
| Host HTTP API, `POST /api/session/prompt` | **works, proven end-to-end** | mint an owner cookie `dsh-auth-<b64url(sha256(authority))>` from the `client-connection/browser-session` secret in `~/.dsh/.credentials.yaml`, then POST `{type:'client-request', method:'session/prompt', payload:{args:{request:{requestId, sessionId, mode:'queue', content:[{type:'text',text}]}}}}` |
| Plugin in the desktop profile (`agent.followup`) | works by construction, not yet executed | Host-process module; `ctx.agents.get(sessionId).followup(createUserMessage(...))`; file/socket watch available |
| MCP notification (`notifications/*`) | does not work | dsh registers only cancelled/progress + tools/list_changed; the rest is dropped |
| `dsh --profile headless --session-id` on an open session | does not work | `SessionAlreadyOwnedError`, exit 1, fail-fast; only works with the app closed |
| `dsh-schedule` task into an existing session | works in-app | `agent.followup` via the `schedule/resolve-agent` waterfall; only as an in-app scheduler |

Probe evidence (`D:\WakeyWakey-probes\wake-probe.mjs`, node, detached via `Start-Process`):
armed `2026-12-09T03:01:30.112Z` (`12:01:30` local), posted `03:02:30.171Z` status 200
`{"ok":true,"value":{"accepted":true}}`, and the idle session started a new turn whose user
message was exactly `WAKE-PROBE 12:02:30` — no polling, no subagent, no user typing.

Consequence for the architecture: the deliverable is a **wake bridge that lives inside the
desktop Host** (plugin) so it can call `agent.followup` directly; the Host HTTP API is the
*probe/test harness* channel, not the product channel, because minting the owner cookie requires
reading `~/.dsh/.credentials.yaml` and any same-user process that reads it becomes a full owner.
The plugin path has the same trust boundary but no credential theft: it runs in the Host and gets
the agent registry legitimately.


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
  clearly reported as undeliverable (`wakey jobs --undelivered`) with a fallback push
  notification (case 6b);
- nothing wakes a *different* session and no data is attributed to the wrong job.

Log: event ts, app stop/start ts, delivery ts, `undelivered` output, notification receipt.

## Case 7 — wake loop guard

Setup: a job that fails in < 1 s; the agent (or a script) reruns it after each wake. Cap = 5
wakes per job per hour (configurable `wake_cap_per_hour`).

Pass criterion:
- exactly 5 wakes for that job id in the first hour, then suppression with a single
  `wake suppressed: cap reached` note (not silence forever);
- a *different* job id is unaffected; the counter resets by window, not by app restart;
- the transcript shows no runaway turns and no crash.

Log: wake timestamps, cap config, suppression note, counter file contents across restart.

## Case 8 — two sessions open

Setup: session A launches job X; session B is open and idle. Event for X arrives.

Pass criterion:
- the wake goes only to A, exactly once; B's transcript unchanged;
- B can still see job X via `wakey jobs` (read-only), but never receives its wake;
- delivery cursor per (session, job) is not shared with B.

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
- the wake channel must be the one probed in Step 4 (Host HTTP for cases, plugin after it
  exists); a subagent notice is not a valid substitute;
- desktop app must stay open except in case 6;
- the dsh profile patch must be reverted after the probe (no leftover MCP/probe entries);
- the probe channel reads `~/.dsh/.credentials.yaml` to mint the cookie: keep those scripts in
  `D:\WakeyWakey-probes`, never ship that read in product code;
- `dry_run` mode (log intended wake, no message) must be exercised first so a bug cannot spam
  the session.
