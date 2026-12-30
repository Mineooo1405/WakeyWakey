# Self-service onboarding — live test plan for project `mock`

**Status: offline plan only. Not executed and not approved for execution.** Every
lab-changing command below is for a later explicit go. The implementation lives
on branch `feat/self-service-up`; deploying a new `wakey.pyz` or restarting a real
session is a separate user-approved step. Nothing in this file applies to
DenseAnalysis.

This plan tests the first **observe-only** project config, the operator-only
widening boundary, hot reload, real progress/exit wakes, and the `smoke-only`
refusal. All workloads are CPU-only mock scenarios already in
`/data/michael/wakeywakey/mock/`. No host `/tmp`, no mock watcher, no GPU.

## 1. Roles and fixed paths

| Actor | May do |
|---|---|
| Fresh project agent A | Create the local observe template from `docs/self-service.md`, validate, run `wakey up`, add a family, submit after widening, consume and note wakes. It never runs `project widen` or `project push`, stops/starts a daemon, or edits the lab directly. |
| User/operator | Approve the run; run the one widening `project widen`; run the listed direct Docker inspection/start/stop/remove commands; approve any cleanup. |

Use project name `mock`, workspace `D:\workspace\wakey-mock`, prefix `mock_`,
and immutable image
`sha256:4547a58e79e750194d9ce14661e9e292b23a3bba90170c445cdfdfb0bbee5139`.
The existing lab folder is `/data/michael/wakeywakey/mock/`; inside the
container it is `/mock/`. A starts a **fresh DSH session whose cwd is the mock
workspace**, reads its own `$env:DSH_SESSION_ID`, and never uses this
WakeyWakey session or an id copied from chat.

## 2. Clean-slate prerequisite (operator, after approval)

Bootstrap is allowed only when the lab has no `mock` config. The old `mock`
config currently on the lab is therefore not evidence for the bootstrap row.
Before this test, with no live mock daemon or mock container:

1. Preserve the v0.3.0 local and lab configs. The operator moves the lab
   `/data/michael/wakeywakey/state/projects/mock.json` into an approved
   `/data/michael/wakeywakey/.trash/<stamp>/` directory (the WakeyWakey rules
   never delete; retain both files and record their sha256). Copy the local
   config and command files into `D:\workspace\wakey-mock\old\` if that does
   not overwrite an earlier archive.
2. Confirm there is no live `mock` daemon, no `mock_*` container (including
   stopped ones), and no queued mock row that could be launched. If any old
   owned container remains, list it and obtain approval before removing it.
3. Check `docker image inspect ...` still has the pinned image above and that
   `/data/michael/wakeywakey/mock/mock_scenarios.py` exists. All new lab
   outputs/logs remain under `/data/michael/wakeywakey/mock/`; the only
   managed state paths used by WakeyWakey are under
   `/data/michael/wakeywakey/`.

If preserving the existing config is not acceptable, do not run destructive
cleanup for this plan: use a fresh project id instead and keep the old `mock`
untouched. The rest of the steps below assume the approved clean slate.

```powershell
$w = 'D:\WakeyWakey\.venv\Scripts\wakey.exe'
$ws = 'D:\workspace\wakey-mock'
$cfg = "$ws\wakey.project.json"
$image = 'sha256:4547a58e79e750194d9ce14661e9e292b23a3bba90170c445cdfdfb0bbee5139'
$ssh = 'ssh'
$sshArgs = @('-o', 'BatchMode=yes', '-o', 'ControlPath=none', 'lab')
```

## 3. Onboarding before any operator widening

| Row | Actor and exact action | Expected result and pass condition |
|---|---|---|
| S1 | A, in `$ws` with `$cfg` absent: `& $w up --project mock` | Exit 1 before any lab change. stderr names `project mock`, `no wakey.project.json`, the absolute `$cfg` path to create, and `docs/self-service.md`; no lab config, daemon or pin is created. This is guidance, not a traceback. |
| S2 | A writes the following JSON using `docs/self-service.md`, then `& $w project validate $cfg` | Exit 0 and `project: OK`. It has submit disabled, no mounts/images/GPU/plans. Record local sha256 `$shaObserve`. |
| S3 | A runs `& $w up --project mock` from `$ws` | Exit 0 and exactly two lines: `coverage ready`, then `policy: successes=wake max_hold_min=30.0`. Lab `state/projects/mock.json` is created with bytes equal to `$cfg`; sha256 equals `$shaObserve`. Exactly one live daemon for `mock`, mode `observe`, poll 10. `wakey health`/doctor shows pin `mock:live`, daemon alive, stream connected/stable. Registration is A's own id. No operator pushed anything. |
| S4 | A repeats `& $w up --project mock` | Exit 0 with the same two-line coverage output; no second daemon, no config overwrite, same daemon id/mode/config sha, same registration. |
| S5 | Before widening, A prepares the trace argv and runs `& $w submit --project-file $cfg --family trace --cpu-only --name trace_progress --cmd-file "$ws\cmds\trace.json"` | Exit 3, refused: `project 'mock' has no submit rights (permissions.submit is false); the operator must widen it with wakey project widen`. Before/after queue counts equal, no job folder/row/container is created. This is expected; do not retry around it. |

S2's exact local file (`wakey.project.json`):

```json
{
  "version": 2,
  "project": "mock",
  "owner": "michael",
  "repo": "D:\\workspace\\wakey-mock",
  "remote": "lab",
  "target": "workspace:D:\\workspace\\wakey-mock",
  "data_root": "/data/michael",
  "workdir": "/mock",
  "container": {"prefix": "mock_"},
  "mounts": {"ro": [], "rw": [], "rw_by_family": {}},
  "gpus": {"allowed": [], "max_concurrent": 0},
  "images": {"allow": [], "pull": "never"},
  "families": {"default": {"timeout_min": 10, "output_gb": 0.01, "max_concurrent": 1}},
  "permissions": {"submit": false},
  "monitor": {"poll": 10}
}
```

The fresh agent must be able to complete S1–S4 from the documentation alone,
without this repository's implementation notes. Record the template path,
the printed `next:` line for S1, both up results, local/lab sha, daemon id,
mode and the plugin registration id. A failed `coverage ready`, a second
daemon, or a lab file differing from the local bytes stops the test.

The negative bootstrap cases (too-short/non-underscore prefix, overlapping
prefix in both directions, existing prefix container, submit true, GPU/plan,
mounts/images) are unit-tested and must not be tried on the live lab because
they intentionally have no safe remote-creation path. Lab collision checks
themselves are read-only during S3.

## 4. Operator widening, fresh observer, and normal family adoption

1. With A stopped, the operator edits the reviewed local `$cfg` (keeping the
   bootstrap fields valid) to the archived v0.3.0 mock execution config plus
   explicit `"permissions": {"submit": true}`. That includes the read-only
   `/data/michael/wakeywakey/mock:/mock` mount, pinned image above,
   `workdir:/mock`, CPU-only empty GPU allow-list, `smoke`/`probe` families
   and the normal smoke-only mock rules. Validate locally and print the diff;
   the only privilege change is the operator-owned permissions/resources.
2. From an ordinary PowerShell, **not** through this WakeyWakey or fresh
   agent session, with `DSH_SESSION_ID` unset, the operator runs the one
   widening command. The CLI refuses when `DSH_SESSION_ID` is set:

   ```powershell
   & 'D:\WakeyWakey\.venv\Scripts\wakey.exe' project widen 'D:\workspace\wakey-mock\wakey.project.json'
   ```

   Exit 0, output names the old observer id from S3 as stopped, shows the lab
   path and local/lab sha256 equal. This works without setting a DSH session.
   The command requests STOP only for the observed observer, waits for it to
   exit, then replaces the config. The old observer refuses protected hot
   reload fields; it must not remain alive with a `reload_error`. If widening
   reports that it is still alive, no upload happened: stop and report.
3. A now runs `& $w up --project mock` from the same workspace. It prints
   coverage ready, starts exactly one **fresh** observer (a new id
   `$observerW`; the S3 id is no longer alive) which reads the widened file
   from start, and keeps A's session id. Repeating `up` now returns the same
   `$observerW` and does not upload/start again. Never run `project widen`
   from the agent.
4. A adds a new family without an operator:

   ```powershell
   & $w family add --project mock --match trace_ --steps 100 --expect-min 31 --progress-at 0.25
   ```

   Exit 0. Local/lab config gain only family `trace`, its front-anchored
   `family_match`, `total_steps:100`, `expect_min:31`, and progress metadata
   (including the explicit standard `WAKEY step=... total=... loss=...`
   regex). No mount/GPU/permission changes. The same fresh observer
   `$observerW` reports the new config sha at a tick boundary and increments
   its generation; `wakey health` still sees A. Its id and `observe` mode do
   not change.
5. A writes `$ws\cmds\trace.json` as the argv list below, prints the submit
   command for the user's approval, then runs:

   ```json
   ["python3", "/mock/mock_scenarios.py", "progress", "--steps", "100", "--step-seconds", "1", "--linger-seconds", "2"]
   ```

   ```powershell
   & $w submit --project-file $cfg --family trace --cpu-only --name trace_progress --cmd-file "$ws\cmds\trace.json"
   ```

   The lab accepts the now-widened submit and returns a real row id. Because
   this daemon is still `observe`, it must not launch anything: wait for the
   row to become `ready` but not leave for `running`, and confirm no
   `mock_trace_progress` container exists yet. Record the returned id as
   `$traceJob`.
6. For this adopted plain container only, after printing the resolved command for
   approval, the operator starts the plain CPU container (no `--rm`, no GPU,
   one CPU/512 MiB, read-only mock mount, label with the real row id):

   ```powershell
   & $ssh @sshArgs "docker run -d --name mock_trace_progress --pull=never --cpus 1 --memory 512m --label wakey.owner=michael --label wakey.project=mock --label wakey.job=$traceJob --workdir /mock --mount type=bind,source=/data/michael/wakeywakey/mock,target=/mock,readonly --entrypoint python3 $image /mock/mock_scenarios.py progress --steps 100 --step-seconds 1 --linger-seconds 2"
   ```

   The still-observe daemon adopts the row/container, emits a **real**
   `progress_check` wake when step reaches 25 (about 24–25 s of worker time),
   then the normal `completed` wake at exit (worker about 102 s; delivery is
   subject to poll/stream and the unchanged wake policy). Pass: seq-backed
   event time/digest names `trace_progress`, progress is exactly once with a
   real observed step/loss, final exit is 0/`completed`, and A acks each with
   `wakey_note` without rerunning. No synthetic event or injected log line.

This row proves the critical new-product claim: an observe-only daemon created
by `wakey up` can emit a real progress wake. It is deliberately not a launcher.

## 5. `up` must not touch a live `smoke-only` daemon

After the adopted progress container is terminal and its wakes are noted, the
operator (with explicit approval) stops **only** the fresh observer
`$observerW` using
`wakey remote daemon lab --project mock --stop <id>` and starts one
smoke-only daemon from the widened config:

```powershell
& $w remote daemon lab --project mock --mode smoke-only --poll 10
```

Record its new id as `$smokeDaemon`, id because A must not stop it.

| Row | Actor and action | Expected result and pass condition |
|---|---|---|
| S7 | A runs `& $w up --project mock` | Exit 1 with the named refusal: daemon `$smokeDaemon` is alive in mode `smoke-only`; project agents may not stop it or start a launcher. The daemon id/pid/mode/status stay unchanged, no observer is started, lab config sha and bytes stay unchanged, and A's existing registration is not rewritten. The remote audit may record the refused `up` call; no upload or daemon start occurs. |
| S8 | With `$smokeDaemon` still alive, A writes argv `["python3","/mock/mock_scenarios.py","ok","--steps","8","--step-seconds","1","--linger-seconds","1"]` to `$ws\cmds\smoke_selfsvc_ok.json` and runs `& $w submit --project-file $cfg --family smoke --cpu-only --name smoke_selfsvc_ok --cmd-file "$ws\cmds\smoke_selfsvc_ok.json"` | After widening, submit is accepted. The untouched smoke-only daemon launches exactly `mock_smoke_selfsvc_ok`; container runs about 10 s, stdout/stderr saved to its job folder, container removed only after save, row completed and A gets the normal completion wake (policy determined wake/held as recorded). No second launch or duplicate. |

At the end, the operator stops `$smokeDaemon` by `--project mock --stop` and
its exact id, inspects leftovers, and lists them for the user. The manually
adopted `mock_trace_progress` (exited normally) and any other retained mock
containers are not removed without explicit approval. DenseAnalysis and its
pinned `wakey.pyz` are never read or touched by this plan.

## 6. Evidence to retain after a future run

For each row save: local time and lab/event time, actor, exact command,
exit code/stdout/stderr, daemon id/mode/config sha/generation, local vs lab
config sha256, A's registration id, queue row id/state, Docker inspect
StartedAt/FinishedAt/OOMKilled/exit code, `wakey jobs`, `wakey health`, the
event seq/digest/host for every progress/exit/held wake, and the final path
plus sha256 of logs saved under the mock lab tree. Record operator widening
and daemon stop/start separately from agent actions. This plan itself is an
offline artefact and changes no lab state.
