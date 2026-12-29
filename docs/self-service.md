# Project self-service (coverage and job families)

This is the one-page contract for a project agent that needs wake coverage. The
operator keeps the privileged commands; the agent gets two workflow commands:
`wakey up` and `wakey family add`. No daemon restart, direct edit on the lab or
hand-written heartbeat is needed.

## What the agent runs

Run from the project workspace, with its normal `DSH_SESSION_ID` in the shell:

```powershell
wakey project validate .\wakey.project.json
wakey up --project PROJECT
wakey family add --project PROJECT --match train_ --steps 1000 --expect-min 180 --progress-at 0.1
wakey status --project PROJECT
```

`wakey up` succeeds only when all of these are true, and prints exactly
`coverage ready` (exit 0):

1. The local project file validates, declares `PROJECT`, and its workspace is
   this live session's cwd. `DSH_SESSION_ID` and the plugin's fresh live-session
   snapshot must agree. A WakeyWakey-workspace session is never accepted for
   another project. A refusal does not touch the lab.
2. The lab already has an operator-published copy of this project. A missing
   lab file is refused: without a baseline, self-service cannot distinguish an
   agent-added family from an arbitrary mount or GPU policy. When the lab copy
   exists, self-service may publish **new job families**, insert new `family_match`
   rules (existing rules keep their relative order), and tune progress
   metadata. Mounts, GPUs, images, target, daemon/resources, wake policy and
   every other field are operator-only. An unsafe diff is refused before upload;
   a half-edited remote file is overwritten only when the change is allowed.
3. One observer daemon for the project is alive. If none exists, `up` starts
   one in `observe` mode, which never launches, stops or signals containers.
   It refuses to start beside a `smoke-only` or other unsafe alive daemon and
   never stops one. Its heartbeat must show the config sha256 just published.
4. This session is registered for the project. Success is audited; a replaced
   registered session gets the normal `session_replaced` notice.
5. Plugin telemetry (`wakey health`) reports this project's pin live, observer
   alive and the configured stream stable or connected. Missing or stale
   telemetry is `not ready: ...` on stderr, exit 1, never a false ready. Use a
   fresh `wakey health`/`wakey doctor` as the diagnostic for the named blocker.

If an existing daemon predates `observe` there is no new heartbeat sha and
`up` reports a timeout rather than starting a second daemon. The operator
installs the new pyz and restarts that old daemon once.

## Family fields and matching

`--match` is a **literal prefix of the job name after `da_`**. It is escaped
and anchored as a regex, then inserted at the front of `family_match`; broad
older rules cannot steal `train_foo` from `--match train_`. Use
`--match train_` for containers `da_train_*`.

| Option | Effect |
|---|---|
| `--steps N` | stores `total_steps` for a `WAKEY step=X total=N ...` line |
| `--expect-min M` | stores `expect_min` (warning context and default timeout); new-family timeout is `max(60, ceil(2*M))`, `M` must be ≤5040 and positive |
| `--progress-at F` | fraction `0 < F <= 1`; sends one progress-check wake when the named `step` reaches `ceil(F*total)`. Omit or use `0` to disable; **new families do not inherit the generic 25% setting** |
| `--progress-regex R` | optional regex with named group `step` (and optional `total`, `loss`); needs active progress |

If `--progress-at F` is positive and `--progress-regex` is omitted, the family
stores WakeyWakey's standard named regex explicitly. A bare `50%` therefore
does not count. A new family gets conservative defaults: `output_gb=5`,
`max_concurrent=1`, timeout from the table above. The command only adds/updates
progress metadata on an already-existing family; it never widens that family's
timeout, disk or concurrency limits. Use `wakey family add --help` for the
synopsis.

`family add` validates locally, saves, publishes by the same allowed diff,
then waits for the running observer's heartbeat to show the new sha256. It
does not stop a daemon, register a session (run `wakey up` for that), or
launch any job. If no observer exists it reports `observer not running — run
wakey up`. Refused changes name the protected path and leave the lab untouched.
A new match rule may target only a family created by the same change; a new
prefix cannot be routed into an operator-owned large allocation, and
`default_family` is operator-only. Repeating an existing rule can tune that
family's progress metadata but cannot widen its limits.

## Hot reload and lifetime

At the **next tick boundary** the observer reloads the project file if its
bytes changed. Only family classification/progress data is adopted. The same
monitor object keeps its running-container set, log/docker cursors, exit
ledger and episode memory, so a still-running job is not started again and an
exit is not published twice. Existing allocations keep their original limits;
new classification applies from that tick onward.

A malformed file or protected edit sets `reload_error` in the heartbeat, keeps
the complete last good config running, and appends one `daemon-config-refused`
audit line per distinct bad sha. Restoring the last good bytes clears the
error and audits a reverted reload without bumping the config generation. A
later valid edit retries, bumps `config_generation`, and audits
`daemon-config-reload`.

`observe` is long-lived. Its idle clock persists in daemon state and resets on
every tick that sees any project container. After **7 consecutive days with
no project container** it exits normally with status `idle_stopped` and an
explicit audit event. `wakey up` starts a fresh observer when work returns.
This never stops a container.

## Operator notes and audit

To start an observer manually: `wakey remote daemon lab --project PROJECT
--mode observe [--dry-run]` (the normal path is the agent's `wakey up`).
Existing `shadow` and `smoke-only` behaviour is unchanged. Deploy/build is a
normal operator release; this feature does not itself deploy anything. The
operator also does the one-time initial publication of each project's config;
after that, agents can add families without another operator round trip.

Events are append-only; attempts are never erased:

| Location | Events |
|---|---|
| local `WAKEY_HOME/audit.log` | `up`, `up-refused` (reason), `family-add`, `family-add-refused` (reason), `register`, `register-refused` (reason), `session-superseded` |
| lab `<wakey dir>/audit.log` | `up` / `family-add` calls, existing daemon start/stop, `daemon-config-reload`, `daemon-config-refused`, `daemon-idle-stop` |

No audit line contains a command environment, credentials or secret values.
The local audit is best-effort like the existing lifecycle log; the remote
`up`/`family-add` audit write must succeed before the operation proceeds.
