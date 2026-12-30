# Project self-service (coverage and job families)

This is the one-page contract for a project agent that needs wake coverage. The
agent gets two workflow commands, `wakey up` and `wakey family add`. A new
project needs no operator round trip for registration or observer-only
coverage. The operator alone can widen the first config into a launcher; the
project agent always stays inside its observe-only configuration.

## What the agent runs

Run from the project workspace, with its normal `DSH_SESSION_ID` in the shell:

```powershell
wakey project validate .\wakey.project.json
wakey up --project PROJECT
wakey family add --project PROJECT --match train_ --steps 1000 --expect-min 180 --progress-at 0.1
wakey status --project PROJECT
```

`wakey up` succeeds only when all of these are true. It prints `coverage ready`
(exit 0), both build lines, one line listing the enabled rules, the effective
policy, and a warning when neither `stall` nor `log_silent` is enabled:

1. The local project file validates, declares `PROJECT`, and its workspace is
   this live session's cwd. `DSH_SESSION_ID` and the plugin's fresh live-session
   snapshot must agree. A WakeyWakey-workspace session is never accepted for
   another project. A refusal does not touch the lab.
2. The project config in the lab is either a safe first bootstrap or an allowed
   change to the existing file. Normally `up` may publish only **new job
   families**, insert new `family_match` rules (existing rules keep their
   relative order), and tune progress metadata. Mounts, GPUs, images, target,
   permissions, daemon/resources, wake policy and every other field are
   operator-only. An unsafe diff is refused before upload; a half-edited remote
   file is overwritten only when the change is allowed. The one bootstrap
   exception is described below.
3. One observer daemon for the project is alive. If none exists, `up` starts
   one in `observe` mode, which never launches, stops or signals containers.
   A live `smoke-only` (or other non-observer) daemon is checked **before** any
   upload, start or registration. In that case `up` refuses and leaves the
   daemon, its rows and the lab config untouched; it never stops one. The
   observer's heartbeat must show the config sha256 just published.
4. This session is registered for the project. Success is audited; a replaced
   registered session gets the normal `session_replaced` notice.
5. Plugin telemetry (`wakey health`) reports this project's pin live, observer
   alive and the configured stream stable or connected. Missing or stale
   telemetry is `not ready: ...` on stderr, exit 1, never a false ready. Use a
   fresh `wakey health`/`wakey doctor` as the diagnostic for the named blocker.

If an existing daemon predates `observe` there is no new heartbeat sha and
`up` reports a timeout rather than starting a second daemon. The operator
installs the new pyz and restarts that old daemon once.

### First config: observe-only bootstrap

The first lab file for a project can be created by the project agent, with no
operator command. The user chooses the project's container prefix. Generate
the config in the project workspace with `project init --observe`; do not hand-write it
or start from launcher-shaped `project init` output:

```powershell
wakey project init --observe --project myproj --container-prefix myproj_ --remote lab --repo .
wakey project validate .\wakey.project.json
```

`--observe` writes only locally and does not probe the lab. It uses the
explicit project name and prefix, defaults `owner` to `michael`,
`data_root` to `/data/michael`, `workdir` to `/data/<project>` and `target` to
`workspace:<absolute repo>`, and accepts `--workdir`, `--data-root` and
`--target` overrides. The generated file has `permissions.submit: false`,
`gpus.allowed: []`, `gpus.max_concurrent: 0`, no mounts, no images, no plans,
the `default` family at 10 minutes / 0.01 GB (concurrency 1), and monitor poll
10. It also writes the monitor rules: `stall` (30 min), `log_silent` (40 min),
`early_error` and `disk_low` (the data root, 50 GB) are enabled;
`queue_empty` and `eta_exceeded` are disabled. `container_exited` remains on by
default and `watcher_dead` stays off. Launcher options such as `--images`,
`--gpus`, `--cpu-only`, mounts or families are refused with `--observe`.

`stall` reads a container's GPU assignment from Docker inspect, not from
`gpus.allowed`, so it still covers an agent-launched GPU container when that
list is empty. `log_silent` covers CPU containers and any container whose GPU
assignment cannot be determined. Every adopted container is therefore covered
by one of those two wake rules.

Then run `wakey up --project myproj` **from that workspace**. The config
intentionally has no data mounts, no images and no GPU allocation, and its
`permissions.submit: false` is required. `images.allow` may be empty only for
this observe-only config; old files without `permissions` keep submit allowed.

Only `up`, never `family add`, may use a missing lab baseline. Before creating
the first file it also requires:

- prefix at least 3 characters and ending with `_`;
- no other lab project's prefix overlaps in either direction;
- no existing lab container, of anyone, whose name starts with the prefix;
- a valid observe-only config with `gpus.allowed=[]`, `plans={}`, no mounts,
  no images and `permissions.submit=false`.

The laptop generates the bytes and sha256. The lab atomically creates the file
only if it is still absent (a unique temporary hard link in the WakeyWakey
trash area; it never overwrites a baseline that appeared concurrently), then
the laptop re-fetches it and requires identical bytes. The bootstrap is a
local-plus-upload safety boundary, not a claim to use a privileged shell.

This first file grants **no execution power**. `wakey submit`, the project
queue and the daemon all enforce `permissions.submit=false`: submit/add is
refused before a row or job folder exists, and a non-shadow launch is refused.
The observer still watches real `PROJECT_*` containers that someone else
started, so it can send real progress and exit wakes. A running smoke-only
daemon is never replaced by the bootstrap observer.

To let the project launch its own jobs, stop after `coverage ready` and tell
the user what remains operator-only. The user can then widen the config as
described under Operator notes. Widening retires the old observer; the project
agent runs `wakey up` again from the same workspace and session. That starts a
fresh observer on the widened file and keeps the same session registration.

If `wakey.project.json` is missing, `wakey up` exits with the path to create
and a pointer to this section. If a live session is missing, its cwd differs
from the declared workspace, or the snapshot does not name that live session,
`up` names the blocker before touching the lab.

`wakey up` also prints the running daemon build and the current laptop build
(first 12 hex characters of the pinned archive sha256). When an alive daemon
was started from a different build it prints `build: outdated`; this is only a
warning. `up` reuses the running observer and never restarts it automatically.
Restarting an old daemon is a separate operator decision. The `rules:` line
lists every enabled monitor rule; a warning follows it if neither `stall` nor
`log_silent` is enabled.

The live acceptance sequence for project `mock` (agent-launched containers
adopted by an observer, real progress/exit wakes, and session takeover) **passed
on 2026-12-30**: A received seq 685/686, B received seq 687 after takeover, and
there were no duplicates. The plan and its recorded result are in
[self-service-live-test-plan.md](self-service-live-test-plan.md).
`project widen` was not exercised; it has unit coverage but **has not been
live-tested**.

## Family fields and matching

`--match` is a **literal prefix of the job name after the project's container
prefix**. It is escaped and anchored as a regex, then inserted at the front of
`family_match`; broad older rules cannot steal `train_foo` from
`--match train_`. For example, with the chosen prefix `demo_cpu_`, use
`--match train_` for containers `demo_cpu_train_*`.

| Option | Effect |
|---|---|
| `--steps N` | stores `total_steps` for a `WAKEY step=X total=N ...` line |
| `--expect-min M` | stores `expect_min` (warning context and default timeout); new-family timeout is `max(60, ceil(2*M))`, `M` must be ≤5040 and positive |
| `--progress-at F` | fraction `0 < F <= 1`; sends one progress-check wake when the named `step` reaches `ceil(F*total)`. Omit or use `0` to disable; **new families do not inherit the generic 25% setting** |
| `--progress-regex R` | optional regex with named group `step` (and optional `total`, `loss`, `step_s`, `peak`, `elapsed`); needs active progress. If the log also has standard `WAKEY step=... total=... loss=...` lines, they alone own step, total and loss statistics; the regex only fills measurements they lack, such as `step_s` and `peak`. Without WAKEY lines the regex behaves as before |

**Each `progress_check` is an extra wake and costs tokens.** Use it for long
jobs, not short ones. The exact per-family setting is
`families.<name>.progress_check_at` in `wakey.project.json` (set `0.0` to turn
it off). With `wakey family add`, omit `--progress-at` or pass `0`; a new family
does not inherit the generic 25% value. A completion or failure wake is still
sent when progress checking is off.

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
normal operator release; this feature does not itself deploy anything.

**Only the operator widens rights.** After reviewing the proposed local
`wakey.project.json`, fill in the desired execution resources (for example
`permissions.submit: true`, a real data mount or mounted rw output, pinned
image IDs, approval plans and any GPU allow-list; validation rejects an
incomplete launcher). From any PowerShell on the laptop, with no WakeyWakey
session or `wakey up` needed, the one operator command is:

```powershell
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' project widen 'D:\workspace\PROJECT\wakey.project.json'
```

`project widen` is for the human operator only. The CLI refuses when
`DSH_SESSION_ID` is set, so an agent session cannot widen its own project;
run the command from an ordinary PowerShell with that variable unset. It first
checks that any live
daemon for the project is an `observe`/`shadow` observer, asks only those exact
ids to stop through their job-scoped STOP files, waits up to 30 seconds for
them to exit, and only then uploads the reviewed local bytes atomically with a
sha256 check. A live `smoke-only` daemon is never signalled: widening refuses
and changes nothing. The ordinary `project push` command still only uploads
and does not retire an observer; protected fields in it still require a
restart and are refused by hot reload. After a successful `project widen`,
the project agent runs `wakey up` again (same workspace and session) to start
one fresh observer from the widened file; it must not need any new operator
action for ordinary family add.

`project widen` was not live-tested. The current acceptance plan stays in the
observe-only configuration and does not run it.

Events are append-only; attempts are never erased:

| Location | Events |
|---|---|
| local `WAKEY_HOME/audit.log` | `up`, `up-refused` (reason), `family-add`, `family-add-refused` (reason), `register`, `register-refused` (reason), `session-superseded` |
| lab `<wakey dir>/audit.log` | `up` / `family-add` calls, existing daemon start/stop, `daemon-config-reload`, `daemon-config-refused`, `daemon-idle-stop` |

No audit line contains a command environment, credentials or secret values.
The local audit is best-effort like the existing lifecycle log; the remote
`up`/`family-add` audit write must succeed before the operation proceeds.

## Paste-ready global rule text for `~/.dsh/rules/wakey.md`

Replace the current **Session registration** and **Before the first launch of
a new set of jobs** sections with the following block. Leave the other rule
sections in place. This is text for the operator to paste; WakeyWakey does not
edit the global rules.

```markdown
**Session registration and project onboarding**

At the start of a session in a project that uses WakeyWakey, the main session
runs from that project's workspace, in its own shell and with its own
`$env:DSH_SESSION_ID`:
`D:\WakeyWakey\.venv\Scripts\wakey.exe up --project <p>`.
This validates the workspace project file, registers exactly this live session
for `<p>`, and starts an observer daemon only when none is alive. Never copy a
session id from chat, a handoff or another shell. If `up` refuses, report its
exact reason and do not bypass it by editing pin files, calling operator
commands or starting a daemon yourself.

If the project file is missing, `up` prints the path to create. The user chooses
the project's container prefix: at least 3 characters ending in `_`. A fresh
agent creates the observe-only first config with
`D:\WakeyWakey\.venv\Scripts\wakey.exe project init --observe --project <p> --container-prefix <chosen-prefix> --remote lab --repo <workspace>`.
Do not hand-write it or start from a template. Validate it with
`wakey project validate`, then run `up`. The first config is allowed only when
every one of these is true:
`permissions.submit=false`; no mounts; no image allow-list; no GPU
allow-list/plans; the prefix overlaps no other project's prefix in either
direction; and no lab container already starts with it. `up` checks these and
creates the lab file atomically only when it is absent. It never overwrites a
concurrent baseline. This first file grants no right to launch or submit a
job; an observer wake does not grant one either. A live smoke-only or other
non-observer daemon is not touched: `up` refuses before upload, start or
registration. Do not stop it.

If the lab already has the project config, `up` may publish only the normal
self-service diff (new job families and their progress metadata/rules).
Mounts, images, GPUs, target, permissions, resources and wake policy are
operator-only. `wakey family add` never bootstraps a project.

Only the user may widen the project for submission. The agent proposes the
local file and exact changes; the user reviews and runs, in PowerShell outside
the agent:
`& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' project widen 'D:\workspace\<p>\wakey.project.json'`.
The agent never runs that widening command. After the user says it is done,
the agent may run `wakey up --project <p>` again from the same workspace.

**Before the first launch of a new set of jobs**

- `wakey up` printing `coverage ready`, both build lines, the `rules:` line and the effective policy
  confirms registration and observation; it is not approval for a job. Report any warning that
  neither `stall` nor `log_silent` is enabled. Report to the user: container prefix, job count,
  total steps and expected minutes per job. Take minutes from stored timings and name the source;
  if there are none, label an estimate.
- Launch nothing until the user approves that job and the coverage report.
  An observe-only config cannot submit at all. A changed prefix, step count or
  job length needs a new report and approval. Each `progress_check` costs an
  extra wake; leave it off for short jobs (`families.<name>.progress_check_at: 0.0`).
```
