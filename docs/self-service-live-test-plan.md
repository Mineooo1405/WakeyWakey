# Self-service onboarding — live test plan and result for project `mock`

**Status: PASSED on 2026-12-30 (Asia/Seoul). R01–R12 were exercised on `mock`;
A received seq 685 and 686, and B received seq 687 after the takeover. There
were no duplicates. Do not rerun this plan by default.** The observer daemon
was `d20261230-152827-0341`, build `3ba99c8497bc`, mode `observe`, poll 10 s;
the terminal config generation was **2**. `project widen` was not exercised and
is **not live-tested**.

This is the completed 2026-12-30 run that replaced the earlier multi-job,
post-widen test. There was **one run, two newly adopted containers, three job
wakes**. All work happened before any `widen`; there was no `widen` row, no
smoke-only row, no host watcher and no second daemon. The long job deliberately
reused `mock_trace_progress`; the build carries the run-identity fix: a new
container gets a row qualified by its immutable Docker ID and never reopens the
old terminal row with that name. The failing job kept its fresh name.

The workloads are the deterministic CPU-only `mock_scenarios.py` scenarios.
A and B are two fresh project-agent sessions in `D:\workspace\wakey-mock`.
Neither is this WakeyWakey session. A owns the operator-approved `docker run`
commands; B only runs `wakey up` and receives the final completion wake.

## 1. What works without `widen`, and what needs it

These are code facts and the behaviour this run verified live. The recorded
outcome is in the result table at the end of §5.

| Capability | Without `widen`? | Reason |
|---|---|---|
| `wakey up` bootstrap and repeated `up` | **Yes** | A safe observe-only config gets a fresh lab baseline and one observer; a second `up` reuses it. |
| `wakey family add` and hot reload | **Yes** | A live observer adopts family classification/progress metadata at its next tick; the running container, row and daemon id stay the same. |
| A runs its own `mock_*` container | **Yes** — not a Wakey permission | The observer adopts the matching container/row. For a newly adopted row it never starts, stops or removes the container; only rows with `launched=true` (started by the daemon) enter its remove path. |
| Real `progress_check`, `completed`, and failure wakes | **Yes** | The observer reads Docker logs/state for adopted rows, even while `permissions.submit=false`. |
| B's `wakey up` while A's job runs | **Yes** | Registration changes routing without replacing the observer. B becomes owner; A gets only the separate `session_replaced` control notice and no later job wake. |
| `wakey submit` | **No — needs `widen`** | With `permissions.submit=false` it exits 3 before creating a row or job folder. |
| Daemon launches/resources from config | **No — needs `widen`** | Mounts, images, GPUs, plans, submit rights and the launcher are operator-owned. `widen` itself has **not been live-tested**. |

`progress_check` is an **extra wake and costs tokens**. It is useful for a long
job; short jobs should disable it. The exact setting is
`families.<name>.progress_check_at` in `wakey.project.json` (set it to `0.0`).
For `wakey family add`, the same setting is `--progress-at`; **omit it** (or
pass `0`) to leave progress checks off. New families do not inherit a generic
25% setting. This plan deliberately enables exactly one check for the 700 s
`trace_` family only, and omits it for the 20 s `fail_` family.

## 2. Clean slate and fixed inputs

The WakeyWakey operator did the archival preparation, never deletion:

- Stopped only mock daemon `d20261230-104343-8c55` through its job-scoped STOP
  flag. A read-only status check showed mock `alive=False`; dense daemon
  `d20261229-135307-ca7d` (pid 2825728, smoke-only) stayed alive and untouched.
- Moved local mock config, command files and workspace registration to
  `D:\workspace\wakey-mock\old\pre-selfservice-20261230-112522\`.
  Active canonical config sha256 was
  `dddd306943ea2413cdfe8eb12c3d0ba0000c8776a5e0b2244d3a45b3361f5537`.
- Snapshotted and removed only the mock routes from the laptop's shared
  policy/pin/registration state. Snapshots of `projects\mock.json`,
  `registrations.json`, `session-pins.json` and `wakey-plugin-state.json` are in
  that archive before the change. Dense's policy, pin, registration and daemon
  were not modified. The active workspace root now has no `wakey.project.json`,
  `cmds\` or `.wakey\`; only `old\` remains.
- Moved the lab config, not deleted it:
  `/data/michael/wakeywakey/state/projects/mock.json` →
  `/data/michael/wakeywakey/.trash/20261230T022522Z/mock.json`, sha256
  `dddd306943ea2413cdfe8eb12c3d0ba0000c8776a5e0b2244d3a45b3361f5537`;
  the active source is absent.
- No `mock_*` or `da_*` container was running. The approved archive-by-rename
  was executed on 2026-12-30: historical `mock_trace_progress` is now
  `archived_mock_trace_progress_20261230` (exit 0, stopped), so the name no
  longer starts with `mock_` and does not block bootstrap. Read-only checks
  found no container whose name starts with `mock_`, no alive mock daemon,
  no active mock config and no active/queued mock row. The command and checks
  are recorded in §3.
- Mock queue retains historical audit rows only: 23 files,
  1 `cancelled`, 11 `done`, 10 `failed`, 1 `launch_failed`; zero active or
  queued rows. `wakey held mock` is 0. Dense's existing state is not touched.
- Immutable image:
  `sha256:4547a58e79e750194d9ce14661e9e292b23a3bba90170c445cdfdfb0bbee5139`.
  `/data/michael/wakeywakey/mock/mock_scenarios.py` exists, sha256
  `0494b899cc16bfff879216b7c95512e2a02ae57631c5b1c31cb0a7a688463a48`.
  All lab outputs stay under `/data/michael/wakeywakey/mock/` (mounted
  read-only at `/mock`); never host `/tmp`, never a GPU.

## 3. Completed clean-slate rename — do not run again

The user approved this command; it was executed on 2026-12-30. It renamed only
the stopped container already created by our mock run, after the inspected
labels above confirmed ownership. The container, logs and exit state remain for
audit; only its name changed, removing the `mock_` prefix collision.

```powershell
ssh -o BatchMode=yes -o ControlPath=none lab "docker rename mock_trace_progress archived_mock_trace_progress_20261230"
```

Read-only checks after the rename showed the old name no longer exists, the new
`archived_mock_trace_progress_20261230` name is stopped, no container name
begins `mock_`, and no mock container is running. `wakey remote daemon lab
--status` listed only dense alive, `wakey held mock` was 0, active mock config
was absent, and all 23 retained mock rows were terminal. No other mock
container was removed. No further lab clean-slate change is required.

## 4. Common commands for A and B

A and B use these exact variables in their own PowerShell sessions:

```powershell
$w = 'D:\WakeyWakey\.venv\Scripts\wakey.exe'
$ws = 'D:\workspace\wakey-mock'
$cfg = "$ws\wakey.project.json"
$image = 'sha256:4547a58e79e750194d9ce14661e9e292b23a3bba90170c445cdfdfb0bbee5139'
$ssh = 'ssh'
$sshArgs = @('-o', 'BatchMode=yes', '-o', 'ControlPath=none', 'lab')
Set-Location $ws
```

Nothing in the lab-changing rows starts until the user says `approved`.
A and B report their own `$env:DSH_SESSION_ID`; `wakey.exe` inherits it from
their shell. Never use this WakeyWakey session's id or a copied id.

## 5. Exact pre-widen matrix — one run

| Row | Actor and exact action | Expected wake / label | Expected duration | Pass condition |
|---|---|---|---|---|
| R01 | A generates the final local observe-only config with `& $w project init --observe …` (§6 command I1), then runs `& $w project validate $cfg` | none, local only | immediate | Init exits 0; validate exits 0 and `project: OK`; `permissions.submit=false`, no mounts/images/GPU/plans, gpus.max_concurrent=0, family `default:10:0.01`, poll 10. Use the generated config directly; do not replace or hand-edit it. |
| R02 | A, in the empty root, runs `& $w up --project mock` | none (management, starts coverage) | bootstrap/readiness wait, not a job | Exit 0; prints `coverage ready`, then `running build: <same 12-hex>`, `current build: <same 12-hex>`, `build: current`, and `policy: successes=wake max_hold_min=30.0`. One new lab config matches local bytes; one observer D1 from this build, mode observe, poll10, generation1; A registered; stream confirmed. No `mock_` job container exists yet. |
| R03 | A repeats `& $w up --project mock` with no change | none | immediate reuse | Same five-line shape with the same build hash; same D1/config sha/generation and A registration; no upload, no second daemon, no restart. |
| R04 | A runs `& $w family add --project mock --match trace_ --steps 70 --expect-min 12 --progress-at 0.1` | none now; enables the one R07 wake | hot reload by next 10 s tick | Exit 0; adds only `trace_` classification and progress metadata (`progress_check_at=0.1`, total 70, expect 12). Same D1; generation becomes 2. |
| R05 | A writes `cmds\trace_refused.json` (§6) and runs `& $w submit --project-file $cfg --family trace --cpu-only --name trace_refused --cmd-file "$ws\cmds\trace_refused.json"` | none — refused **before** widen | immediate local refusal | Exit 3; stderr says project `mock` has no submit rights (`permissions.submit is false`) and names `wakey project widen`. No row/folder/container created; row files and held stay unchanged. Do not retry around it. |
| R06 | A runs Docker command **D1** (§6) from its own shell | none at launch; observer adopts within one tick | worker ~700 s (11 min 40 s) plus polling | Docker returns a container id. Within one poll a new row `mock-adopted-trace_progress-<cid12>`, name `trace_progress`, family `trace`, is running/adopted; same container remains running and the old terminal row is unchanged. No other wake before R07. |
| R07 | A waits for and notes the first real job wake; do not stop or rerun the job. | **A only:** `progress_check`, job `trace_progress`, step 7/70 (10%), finite loss, once | step 7 printed ~60 s after start; wake ~60–85 s including poll/delivery | `to:` is A's id, seq-backed event has real WAKEY step/loss/ETA; exactly one check; row/container still running. Ack once with `wakey_note` using job name `trace_progress`. A job-wake count = 1. |
| R08 | While D1 is still running, A runs `& $w family add --project mock --match fail_ --steps 3 --expect-min 2` (no `--progress-at`: off) | none from setup; real failure is R09 | hot reload ≤10 s | Exit 0; family `fail_` added, same observer D1, generation **2** (`trace_` is kept, so the number does not advance to 3). D1 container id/start unchanged; it keeps running and is neither lost nor reported twice. No additional progress_check. |
| R09 | A runs Docker command **D2** (§6) from its own shell | **A only:** `container_exited`, label `exception` (not `unknown_failure`/`timeout`), job `fail_exception_s2`, exit 1, once; digest includes the Python traceback tail | worker ~20 s + observation/delivery ≤~25 s | `to:` A; label `exception`; stdout and stderr were read; tail contains `RuntimeError: mock_exception: deliberate failure for WakeyWakey`; row failed, both log paths/evidence present. The adopted container stays present in Docker (exited) for inspection; daemon removes only containers it launched. No `progress_check` for this short job. Note once with job `fail_exception_s2`. A job-wake count = 2. |
| R10 | After R09 is noted and D1 is confirmed still running, A prints exactly `HANDOFF_READY — open session B now`, then stops work and leaves D1 alone. | none new for A | must print with roughly 8–9 min still left on D1 | The 700 s job has not exited and neither A nor B has taken over yet. If D1 already exited, this attempt fails: report, do not rerun. A has exactly two job wakes so far. |
| R11 | User opens fresh B; after `approved`, B runs `& $w up --project mock` while D1 still runs. | No job wake caused by `up`. A gets one separate control notice `session_replaced`; **not a job wake**. B gets none yet. | management command, should finish well before D1's completion | Exit 0 with `build: current`; it reuses same observer D1 (no new daemon/id/restart), same config sha/generation **2**. Registration names B's own id; A retired. Record A's control notice seq separately. |
| R12 | B waits for the next real job wake and notes it once. | **B only:** `container_exited`, label `completed`, job `trace_progress`, exit 0, exactly once | D1 worker ~700 s total (≈11 min 40 s) + poll/delivery ≤~25 s | `to:` is B only; seq after R11; no second progress_check and no duplicate completion. New row done; Docker FinishedAt gives duration around700 s, logs saved; A receives no job wake after replacement. B job-wake count = 1. |

**End-state totals:** A = exactly 2 job wakes (`progress_check` R07 + `exception`
R09), B = exactly 1 job wake (`completed` R12). The R11
`session_replaced` notice to A is a control notice, not a job wake. Total = 3
job wakes, far under 20 per session. Real wakes only: no synthetic event, no
injected log line, no timeout/held release, no approve/up job wake. The 20 s
failure is not counted as R08's wake; family-add produces no job wake.

**Recorded result (2026-12-30):** R01–R12 passed; the build was
`3ba99c8497bc` and the terminal config generation was 2. The three real job
wakes were:

| Row | Recipient | Seq | Event / label | Job | Observed |
|---|---:|---:|---|---|---|
| R07 | A | 685 | `progress_check` / `progress_check` | `trace_progress` | once |
| R09 | A | 686 | `container_exited` / `exception` | `fail_exception_s2` | once |
| R12 | B, after takeover | 687 | `container_exited` / `completed` | `trace_progress` | once |

There were no duplicate job wakes. `widen` is outside this matrix and was not
live-tested.

Stop and report immediately, do not retry, if any wake is missing, duplicated,
or misrouted; if `up` creates a second daemon or a build says `outdated`; if
R03 changes state; if R05 is accepted; if R07/R09/R12 have the wrong label/job/
exit or missing log evidence; if the R08 hot reload loses or restarts D1; or
if A gets any job wake after R11. Leave containers/rows as evidence.

## 6. Exact inputs and direct Docker commands

**I1 — R01 observe-only init.** Run by A only after approval. `--observe` writes
the final config locally without a remote probe or SSH call. It requires no
image ID and does not emit launcher defaults; use its output directly and do
not replace or hand-edit it.

```powershell
& $w project init --observe --project mock --container-prefix mock_ --repo $ws --file $cfg --remote lab --data-root /data/michael --workdir /mock --target "workspace:$ws"
& $w project validate $cfg
```

The generated `$cfg` must load with `owner: michael`, `remote: lab`,
`target: workspace:$ws`, `data_root: /data/michael`, `workdir: /mock`,
`container.prefix: mock_`, `permissions.submit: false`, no mounts
(`ro`, `rw`, `rw_by_family` all empty), `images.allow: []`,
`gpus.allowed: []`, `gpus.max_concurrent: 0`, `plans: {}`, default family
`10` min / `0.01` GB with concurrency `1`, and monitor poll `10`. The normalized
file also carries the usual optional defaults (disk, wake cap, external watcher
disabled). No hand-written JSON block is needed.

**R05 command file `$ws\cmds\trace_refused.json`:**

```json
["python3", "/mock/mock_scenarios.py", "ok", "--steps", "8", "--step-seconds", "1", "--linger-seconds", "1"]
```

**D1 — R06 trace job, run by A from `$ws` after approval.** No `--rm`, no GPU;
`trace_` selects progress at 10%. The job name is `trace_progress` —
deliberately reused after the old run; the operator renamed
only the old Docker container, not the historical queue row. The worker
prints 70 WAKEY lines, steps 1→70, 10 s apart and lingers 10 s after step 70
(~700 s). The row's job id is assigned only after Docker returns the immutable
container id: expect `mock-adopted-trace_progress-<first 12 id characters>`
and record the actual `job_id` plus full `container_id`. The `wakey.job` label
in D1/D2 is the old readable reservation; it is not the identity of the new run.

```powershell
& $ssh @sshArgs "docker run -d --name mock_trace_progress --pull=never --cpus 1 --memory 512m --label wakey.owner=michael --label wakey.project=mock --label wakey.job=mock-adopted-trace_progress --workdir /mock --mount type=bind,source=/data/michael/wakeywakey/mock,target=/mock,readonly --entrypoint python3 $image /mock/mock_scenarios.py progress --steps 70 --step-seconds 10 --linger-seconds 10"
```

**D2 — R09 failing job, run by A from `$ws` after approval and after R08.**
It uses the fresh job name `fail_exception_s2`. `fail_` has progress disabled;
it prints one line, sleeps 20 s, then raises on stderr and exits 1.

```powershell
& $ssh @sshArgs "docker run -d --name mock_fail_exception_s2 --pull=never --cpus 1 --memory 512m --label wakey.owner=michael --label wakey.project=mock --label wakey.job=mock-adopted-fail_exception_s2 --workdir /mock --mount type=bind,source=/data/michael/wakeywakey/mock,target=/mock,readonly --entrypoint python3 $image /mock/mock_scenarios.py exception --linger-seconds 20"
```

No `wakey submit`-accepted rows are used. R05 is a refusal only. The direct
`docker run` calls are A's own actions after approval; the user never relays a
Docker command for this plan. D1 and D2 are newly adopted rows and stay in the
queue; Docker also keeps both exited containers for inspection. `_close_launched`
only removes active rows with `launched=true`, and a newly adopted row does not
have it. Therefore **the daemon does not remove D2**; an earlier statement that
it would was wrong. A successful log save is still required evidence, not a
removal trigger. Expect D2's row id to be
`mock-adopted-fail_exception_s2-<first 12 id characters>`. Leave the containers
and rows for later inspection. If either expected adopted id is missing, the
row's `container_id` is not the full id printed by `docker inspect`, or an old
terminal row is reopened, stop and report instead of counting the row as pass.

## 7. Operator commands — none of these is run by A or B

**This plan needs no `widen`.** `project widen` was not live-tested. Only if
the user separately decides to widen an operator-reviewed valid launcher file,
run this in an ordinary PowerShell outside an agent session (clear the
inherited session id only for the child, then restore it):

```powershell
$w='D:\WakeyWakey\.venv\Scripts\wakey.exe'; $cfg='D:\workspace\wakey-mock\wakey.project.json'; $ErrorActionPreference='Stop'; $sid=$env:DSH_SESSION_ID; $env:DSH_SESSION_ID=$null; & $w project widen $cfg; $rc=$LASTEXITCODE; if($null -ne $sid){$env:DSH_SESSION_ID=$sid}; $rc
```

There is no widened candidate and the command above is not part of R01–R12.

**Completed 2026-12-30 — do not run again.** After the mock result, the dense
daemon was moved to the uploaded build `3ba99c8497bc` only after a read-only
check estimated **0** wakes that the new container-id tracking could send for
old finished rows/containers. No `da_*` container was running, dense had no
active row, no pending/held wake, no id-keyed delivered exit, no unfinished exit
claim, and the old monitor had no running container. The old dense daemon was
stopped by its recorded id; status was allowed to reach `alive=False` before
the same config was started again, poll 60.

The first restart was smoke-only (`d20261230-154814-f78b`). On the user's
correction it was stopped and the same config was restarted in **observe** mode,
because `wakey up` refuses a project with a live smoke-only daemon. The final
dense daemon is `d20261230-155449-42ed` (pid 3319353), mode **observe**, build
`3ba99c8497bc`, config sha256
`7fb9ed5a31f1a574c682dc25e668580cb134e7d128144d74ae56c917fc279f6a`, poll 60.
From the code, observe still runs the same monitor rules and progress checks
as smoke-only (`daemon.py` tick, `_checkpoint`), launches nothing (dispatch is
only for smoke-only), and an existing observe daemon is accepted by `wakey up`
for a properly registered live DenseAnalysis session. Neither `wakey up` nor
registration was run by this operator.

During the five minutes after the observe start no wake was sent (the last
delivery stayed at `2026-12-30T06:41:03.215Z`, mock's seq 687), the local
delivered count and stream offset stayed unchanged, no `da_*` container ran,
and `wakey health` was OK. The commands used for the move were:

```powershell
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' remote daemon lab --project dense --stop d20261229-135307-ca7d
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' remote daemon lab --status
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' remote daemon lab --project dense --mode smoke-only --poll 60
# corrected: stop only the smoke-only restart, wait for alive=False, then
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' remote daemon lab --project dense --stop d20261230-154814-f78b
& 'D:\WakeyWakey\.venv\Scripts\wakey.exe' remote daemon lab --project dense --mode observe --poll 60
```

The mock daemon was stopped only after the test by its job-scoped STOP flag;
the mock route was removed with `wakey pin --remove mock`, so the planned stop
is reported as `mock:retired`. Its four containers (including the two archived
ones), all 26 queue rows and its logs were kept. Do not start a mock daemon
again for this completed plan.

## 8. Evidence

For every wake record local received time, event time, host, `to:`, seq,
project, rule, label and job. Save each `wakey_note` result (with the job name),
command exit/stdout/stderr, local/lab config sha256, daemon id/mode/generation,
row id/state, Docker StartedAt/FinishedAt/exit code/OOMKilled, and log paths
with sha256. Record R11's control notice separately from the three job wakes.
Never paste credentials. This plan changes nothing by itself.

## 9. Archived prompts from the completed run — do not rerun

These prompts are retained as evidence of what A and B were asked. They describe
the run before it happened; the result is recorded in §5 and the cleanup in §7.

### Prompt A — first fresh session

```text
You are fresh project agent A for the WakeyWakey self-service live test in project `mock`.

Before anything else, read C:\Users\Minh\.dsh\AGENTS.md and report your own $env:DSH_SESSION_ID from your own shell. Never copy a session id from chat, a file, this WakeyWakey session, A/B history, or DenseAnalysis. Then read D:\WakeyWakey\docs\self-service.md and D:\WakeyWakey\docs\self-service-live-test-plan.md. For this test those two docs win wherever C:\Users\Minh\.dsh\rules\wakey.md or other old text disagrees.

Work only in D:\workspace\wakey-mock. You are A. This is one pre-widen run, R01–R10 only, on CPU mock project `mock`. Do not run `project widen` or `project push`, do not stop/start a daemon, do not touch DenseAnalysis or its pinned pyz. Session B does not exist yet. The WakeyWakey operator completed and recorded the clean-slate archive in §2; before running, confirm no mock daemon/config is active and no container name still begins `mock_`. Until I say `approved`, only read and report your own id; do not publish config, add a family, submit, run Docker, or start anything.

After `approved`, execute R01–R10 sequentially exactly as written. Run I1's `wakey project init --observe` command to generate the final local observe-only config directly, validate it (do not replace or hand-edit it), then run `wakey up --project mock`; record its exact five lines including running/current build. Repeat `up` unchanged. Add family trace_ with the exact progress setting, then prove submit is refused. Run D1 yourself from your shell after approval; record container id and adoption, wait for the real progress_check, note it once with wakey_note. While D1 still runs, add family fail_ (progress off), confirm same daemon/container, run D2 yourself, receive and note the exception wake with its traceback. If any label is wrong or a wake is duplicated/missing, stop and report, never rerun.

When R09 is noted and D1 is still running, print exactly HANDOFF_READY — open session B now, stop all work, and leave D1 alone. Expect one separate [wakey] session_replaced control notice after B registers; record its seq, do not count it as a job wake and do not handle later job wakes (report their seq only). Your job-wake total must be exactly 2: trace_progress progress_check and fail_exception_s2 exception. Report times, seq, labels, job names, rows, daemon id, local/lab sha and exit codes. Do not wait in a loop.
```

### Prompt B — fresh second session

```text
You are fresh project agent B for the WakeyWakey self-service live test in project `mock`. A is a different fresh session; you are not A.

Before anything else, read C:\Users\Minh\.dsh\AGENTS.md and report your own $env:DSH_SESSION_ID from your own shell. Never copy A's id, an id from chat, a file, this WakeyWakey session, or DenseAnalysis. Then read D:\WakeyWakey\docs\self-service.md and D:\WakeyWakey\docs\self-service-live-test-plan.md. For this test those two docs win wherever C:\Users\Minh\.dsh\rules\wakey.md or other old text disagrees.

Work only in D:\workspace\wakey-mock. You are B, opened only after A printed HANDOFF_READY while its single 700 s mock_trace_progress job was still running. Until I say `approved`, only read and report your own id; do not run up or anything else. After approval, run only `wakey up --project mock`, then wait for the next wake and execute R11–R12 exactly. Do not run Docker, submit, family add, widen, push, or stop/start any daemon, and never rerun A's job.

R11: wakey up must reuse A's existing observer D1 (same id, no restart), print build current and the same config sha/generation, and register your own id as owner. A gets only a separate session_replaced control notice, not a job wake. R12: the next job wake must come to you only, exactly once, as container_exited / completed for job trace_progress, exit 0, with real Docker duration around 700 s and saved logs. Note it once with wakey_note using trace_progress. Your job-wake count must be exactly 1. If you get any earlier job wake, a duplicate, wrong label/job/to, or up starts a second daemon or restarts D1, stop and report the seq and evidence; do not retry. Report times, seq, to, labels, row/id/duration and local/lab sha. This run has no widen and no post-widen phase.
```
