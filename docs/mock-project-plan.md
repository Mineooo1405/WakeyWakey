# Mock project plan — offline only, revised 2026-12-27

Status: **prepared offline; not approved for execution**. Nothing in this plan has been
created on the lab, submitted, run, deployed or restarted. The next action is the user's
explicit go. DenseAnalysis stays on its pinned `wakey.pyz`; its pins, queue, daemon, files and
cards are not changed by this plan. Mock wakes are report-only: no playbook rerun and no
automatic stop, restart or queue change. A wake routed to the wrong session is reported by
`seq` only.

The worker is [scripts/mock_scenarios.py](../scripts/mock_scenarios.py). The fresh agent owns
the workspace, config, command files, registration and every submit; this repository owns no
file under `D:\workspace\wakey-mock`.

## 1. Fixed boundaries

- Laptop workspace: `D:\workspace\wakey-mock`, outside the WakeyWakey repository. A separate
  fresh live session A starts there and registers itself; a second fresh live session B also
  starts there and registers itself for the handoff. Neither registration is run by the
  WakeyWakey session or copied from chat.
- Mock payloads on the lab exist only under `/data/michael/wakeywakey/mock/`: `code/` is
  read-only input and `out/` is the only writable job output. Standard wakey queue, event,
  audit and daemon state remain in wakey's own state directory. No payload or log is written
  to `/tmp` on the host. The worker writes only stdout/stderr, except `--artifact`, which names
  a path under `/mock/out`.
- Project `mock`, prefix `mock_`, no GPU: no `--gpus`, no CUDA, no model or dataset input.
  Every mock container is CPU-only and bounded below three minutes. The normal smoke-only
  launch applies `--cpus 1 --memory 512m`, `--pull=never`, no `--rm`, and the labels
  `wakey.owner=michael`, `wakey.project=mock`, `wakey.job=<job id>`.
- There is **no mock watcher**, monitor process or host-side job loop. Jobs are submitted to
  the queue with `wakey submit`; the one daemon runs
  `wakey remote daemon lab --project mock --mode smoke-only --poll 10`. It launches only
  `smoke_*` rows of family `smoke`. The single progress-check container is launched by the
  fresh agent as a plain `mock_` container and adopted by that daemon.

### Two constraints the go must acknowledge

1. `/data/michael/wakeywakey/mock/` is inside the wakey directory. The repository's general
   rule says a job never mounts that directory. `Daemon._launch` passes `wakey_dir=""` to
   `project.docker_argv` (daemon.py:824), so the existing smoke-only path does not enforce the
   mount guard itself. This plan uses the user's explicit mock-only path and does not
   generalise it. If the user's go does not authorise this narrow exception, change the lab
   root or approve a guard change; do not silently widen the exception.
2. `project.py:920-927` fixes the smoke-only container work directory to `/tmp`. That is a
   path inside the disposable container, not a host-lab `/tmp` write. The worker uses it only
   as cwd and writes no file there. A literal ban on even the container cwd `/tmp` cannot be
   met by today's `smoke-only` launcher without a code change.

## 2. What changed from the 2026-12-21 proposal

| old proposal | corrected plan |
| --- | --- |
| workspace under `D:\WakeyWakey\.tmp\mock-workspace` | `D:\workspace\wakey-mock` |
| scratch under `/tmp/wakey-michael-mock` | mock payloads only under `/data/michael/wakeywakey/mock/`; no host `/tmp` files |
| project-scoped watcher/launcher plus monitor/daemon | no mock watcher; `wakey submit` → smoke-only daemon; one externally started container is adopted |
| a GPU family/card and real `stall` test | no GPU at all; GPU/stall/OOMKilled/disk/restarting/watcher cases stay unit tests |
| broad matrix with log_silent, eta_exceeded, results_ready claimed absent or optional | all three rules already exist (`monitor.py:1125-1181`, `monitor.py:1673-1692`): retain bounded CPU rows M07–M09 below; everything else not listed stays unit-tested |
| synthetic progress controller | real daemon `_checkpoint` wakes on the adopted CPU progress row: it can send a real `progress_check` wake without a code change |

Other old entries (`missing_file`, import/shape errors, redeliver, lost/dead/disk etc.) are not
live rows. Their existing unit tests remain the coverage; the live matrix below is deliberately
smaller.

## 3. Fresh-agent setup (write/upload commands are shown for approval first)

The fresh agent first reads the repository rules and this plan, confirms the two constraints
above in the user's go, and records every command it will run. It resolves an already-present
CPU-capable image by immutable ID (`docker image inspect` on the lab is read-only); no image
is pulled. Let these PowerShell variables hold literal paths/IDs for the rest of the run:

```powershell
$w = 'D:\WakeyWakey\.venv\Scripts\wakey.exe'
$ws = 'D:\workspace\wakey-mock'
$cfg = "$ws\wakey.project.json"
$image = '<sha256:… already on lab, user-approved>'
$ssh = 'ssh -o BatchMode=yes -o ControlPath=none lab'
```

After approval, create only the two mock directories on the lab and upload the worker source
from this repository to the read-only mount. Run its syntax check inside the same image (or
plain `python3 -m py_compile` on the lab if that is the approved CPU image; no GPU). Print,
then run after approval:

```powershell
& $ssh "mkdir -p /data/michael/wakeywakey/mock/code /data/michael/wakeywakey/mock/out"
scp D:\WakeyWakey\scripts\mock_scenarios.py lab:/data/michael/wakeywakey/mock/code/mock_scenarios.py
& $ssh "python3 -m py_compile /data/michael/wakeywakey/mock/code/mock_scenarios.py"
```

Initialize in `$ws`, then edit the generated JSON (a file write, not a lab write) to the
baseline below. `--gpus none` is the CLI's accepted CPU spelling; no CPU job has a device.
`--target` is the actual fresh workspace, not the legacy Dense target.

```powershell
Push-Location $ws
& $w project init --project mock --container-prefix mock_ --repo $ws --remote lab `
  --data-root /data/michael --workdir /mock/out `
  --target 'workspace:D:\workspace\wakey-mock' --gpus none --images $image `
  --mount-ro /data/michael/wakeywakey/mock/code:/mock/code `
  --mount-rw /data/michael/wakeywakey/mock/out:/mock/out `
  --family smoke:3:0.01 --family probe:4:0.01
Pop-Location
& $w project validate $cfg
& $w project push --remote lab $cfg
```

Before `project push`, the fresh agent sets these fields in the generated file and re-runs
`project validate`; it reports the complete file and its sha256.

- `target`: `workspace:D:\workspace\wakey-mock` **and** `monitor.target`:
  `workspace:D:\workspace\wakey-mock`. The daemon's progress event uses
  `monitor.target` (daemon.py:615), not `target`. `monitor.poll` may remain 60; the daemon's
  `--poll 10` drives adoption and checkpoints.
- `families.smoke`: `expect_min: 3`, `progress_check_at: 0`, `max_concurrent: 1`,
  `timeout_min: 3`, `output_gb: 0.01`, and `image: $image`. Auto-launched smoke rows skip the
  daemon checkpoint by name (`daemon.py:625`); `expect_min: 3` is the measured-family value
  needed by the too-fast check.
- `families.probe`: `expect_min: 31`, `progress_check_at: 0.25`, `max_concurrent: 1`,
  `total_steps: 12`, `timeout_min: 4`, `output_gb: 0.01`, `image: $image`, and
  `progress_regex`:
  `WAKEY\s+step=(?P<step>\d+)\s+total=(?P<total>\d+)\s+loss=(?P<loss>\S+)\s+step_s=(?P<step_s>[0-9.]+)\s+elapsed=(?P<elapsed>[0-9.]+)`.
  `expect_min` must be strictly greater than `checkpoint.MIN_EXPECT_MIN == 30` for a checkpoint
  to be allowed; 31 is intentional. `probe` is not a smoke-only launchable family: its row is
  `would_launch` and is adopted from the externally started container.
- Baseline `rules`, all explicit so no inherited lab default surprises:
  `container_exited: {enabled:true}`; `early_error:{enabled:false}` (avoid a second wake for
  the same Python failure), `queue_empty:{enabled:false, empty_min:0.5}` (turned on only for
  M11), `log_silent:{enabled:true, silent_min:0.25}`, `eta_exceeded:{enabled:true,
  expected_min:1.0, factor:1.0}`, `results_ready:{enabled:true,
  globs:["/data/michael/wakeywakey/mock/out/ready.json"]}`. Keep `stall`, `watcher_dead`,
  `disk_low`, `oom_killed`, `restarting` off; no rule file is passed to the daemon (it loads
  the project's rules only).
- `gpus.allowed: []`, `wake.cap_per_hour`/existing caps unchanged, policy is laptop-side.
  The daemon has no mock GPU path and cannot touch Dense's rows.

The fresh agent then registers itself, from its own live shell in `$ws` (CLI reads its
`$env:DSH_SESSION_ID`; never pass a copied id and never use the WakeyWakey session):

```powershell
& $w register --project mock
& $w pin --list
& $w project show $cfg
```

Pass: registration names A's own live id and workspace `D:\workspace\wakey-mock`; the default
`pin --list` is `mock: session-<A>` from `D:\WakeyWakey\.wakey\registrations.json`. Only the
user approves and runs the remote daemon start; show its dry run first:

```powershell
& $w remote daemon lab --project mock --mode smoke-only --poll 10 --dry-run
& $w remote daemon lab --project mock --mode smoke-only --poll 10
```

The first command is read-only and prints the exact server argv/env. The start returns the
mock daemon id; the fresh agent records it as `$daemonA` and never stops a daemon by pid or by
name from another project. The user runs the second only after approval. Baseline laptop wake
policy is `& $w policy mock --successes hold --max-hold-min 120`.

### Command files and submit template

Each row uses a small JSON list in `$ws\cmds\<row>.json`, e.g. M01 is
`["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
The fresh agent writes that file and prints the command. The exact submit form for every row
is then:

```powershell
& $w submit --project-file $cfg --name <name> --family <family> --cpu-only --cmd-file "$ws\cmds\<row>.json"
```

`wakey submit --dry-run ...` first shows the read-only preflight. A submit is a queue write on
the lab; only the user's go approves those writes. No submit is made by this preparation.
`--family smoke` for the auto rows is always `--cpu-only`; `progress_check` is family `probe`,
also `--cpu-only`, and is the one row not submitted through this template (section 4 M06).

`$wakey` below always means the literal `$w`; `$cfg` is the mock project file. No `WAKEY_HOME`
override is used: the repo executable uses its install home as documented. Timings are planned
wall budgets from the configured sleep/poll/threshold values, not measured results.

## 4. Live matrix: exact scenario, expected event, duration, pass

Batches are sequential. **Batch 1 belongs to session A (M01–M09). Session B owns M10–M15.**
No completed success is delivered actively under the baseline hold policy; a success becomes
one `held` wake only at the release condition. Count both delivered and journaled rows when
checking a row's accounting.

### Session A — baseline, no queue_empty, no early_error

M01. **Finish ok.** Name `smoke_m01_ok`, family `smoke`; cmd-file argv
`["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
Submit the template above. Run body about 2 s; assert terminal within 30 s (up to two 10 s
daemon polls). Expected: daemon launches `mock_smoke_m01_ok`, terminal
`container_exited`/`completed`, exit 0 recorded, journaled `auto-digest`, held; **zero active
wake**. Pass: container exists/ends 0, `wakey held mock` has one new row, `wakey jobs/status`
shows terminal, no failure/warning label.

M02. **Too fast.** Name `smoke_m02_fast`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","too_fast","--linger-seconds","0"]`.
1 s or less planned; terminal within 30 s. Expected today: same completed/held path as M01.
**Known gap:** `Daemon._emit_exit` (daemon.py:1129-1158) builds evidence with container, exit
code, status and source only; it supplies neither `expect_min`, duration nor a start time to
the digest. The holder `digest._pace_note` exists (`digest.py:330-352`) and unit tests cover it,
but a smoke-only completion cannot attach `finished too fast` in this build. Pass for current
code: correct completed/held row with zero active wake. Acceptance for the too-fast note:
**FAIL / known defect to fix and unit-test**, not silently counted as working. Do not add a
second wake or change code during this run.

M03. **Exception.** Name `smoke_m03_exc`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","exception","--linger-seconds","0"]`.
Immediate Python traceback, exit 1; terminal next poll (≤20 s). Expected: one delivered
`container_exited`/`exception` to A; `early_error` stays off so not a second wake. Pass:
first digest line labels `exception`, non-zero code, traceback is in log tail/scan, held count
unchanged.

M04. **Exit 137.** Name `smoke_m04_kill`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","exit137"]`. `SIGKILL` inside the container gives
Docker exit 137 with `OOMKilled=false`; terminal next poll (≤20 s). Expected: one delivered
`container_exited`/`killed` (the digest classifier's 128+SIGKILL fallback; not
`unknown_failure`, not `oom_killed`). Pass: inspect/label say 137, Docker OOMKilled false,
label exactly `killed`; no held success.

M05. **NaN.** Name `smoke_m05_nan`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","nan","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
Finite first step, then `WAKEY step=2 total=2 loss=nan …`, exit 2 after about 2 s; terminal
next poll (≤20 s). Expected: one delivered `container_exited`/`nan_loss` from the failed exit
classifier. `early_error` is off and smoke names are skipped by the daemon checkpoint, so no
extra `progress_check`/`early_error` wake is expected. Pass: label `nan_loss`, digest/log shows
the NaN line, exit 2, held unchanged.

M06. **Progress check (the adopted CPU row; no mock watcher).** The fresh agent first submits
normally: name `progress_check`, family `probe`, **not** `smoke_*`, argv
`["python3","/mock/code/mock_scenarios.py","progress","--steps","12","--step-seconds","1","--linger-seconds","2"]`.
The submit creates one `ready` row and records its printed `job_id` as `$pgjob`. It is
intentionally not launchable in smoke-only (`would_launch`). Then, after approval, the fresh
agent prints and runs the exact guarded manual CPU launch under the mock project's id:

```powershell
& $ssh "docker run -d --name mock_progress_check --pull=never --cpus 1 --memory 512m --label wakey.owner=michael --label wakey.project=mock --label wakey.job=$pgjob --workdir /mock/out --mount type=bind,source=/data/michael/wakeywakey/mock/out,target=/mock/out,readonly --mount type=bind,source=/data/michael/wakeywakey/mock/code,target=/mock/code,readonly --entrypoint python3 $image /mock/code/mock_scenarios.py progress --steps 12 --step-seconds 1 --linger-seconds 2"
```

Use the image ID the fresh agent resolved; this is the only direct `docker run`, a plain
`mock_` container with no `--rm`, no GPU and the same payload mount. The fresh agent must
confirm the module/docker syntax and labels before the command. Do not add a daemon/queue
mount or write outside `/mock/out`. Body about 13 s; next 10 s daemon tick adopts it and reads
`docker logs --timestamps` through `_progress_text`; at step 10 of 12 (about 83% ≥ 25%,
`expect_min=31 > 30`) it emits a real project wake `progress_check` to A at
`monitor.target`. The next applicable tick closes the adopted row on its normal exit. Expected:
one delivered `progress_check` with percent/step/total/loss/ETA, then one held `completed`
accounting row; no stop/kill and no duplicate terminal. Pass: delivered digest names
`progress_check`, percent from steps ≥25, finite loss/step count from the real logs, adopted
row true and terminal exit 0, held count +1, container still present (adopted rows are not
auto-removed). Budget ≤40 s plus one tick. If the first tick misses the 25% threshold, rerun
only after checking the actual log/step time; do not shorten config silently.

M07. **Existing log_silent rule.** Name `smoke_m07_silent`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","silent","--quiet-seconds","35"]`.
One startup line, then no output 35 s; `rules.log_silent.silent_min=0.25 min` = 15 s.
For a CPU-only container `_check_log_silent` (`monitor.py:1125-1149`) uses in-container log
activity; `stall` does not apply. Expected: one delivered jobless-in-job `log_silent` around
the 20 s tick (CPU never stall), then terminal `completed` held (one accounting row), zero
other active wakes. Budget ≤50 s. Pass: one log_silent digest with idle_min ≥0.25, no early
error/kill, terminal exit 0 held; no rearm until a new line/next lifetime.

M08. **Existing eta_exceeded rule.** Name `smoke_m08_eta`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","ok","--steps","8","--step-seconds","10","--linger-seconds","1"]`.
Standard progress every 10 s keeps log activity fresh; body ≈71 s. `rules.eta_exceeded`
expects `1.0 minute × factor 1.0` = 60 s. `_check_eta_exceeded` (`monitor.py:1151-1180`) uses
Docker's actual StartedAt and emits once strictly past 60 s (about tick 70), not a second
time. Expected: one delivered `eta_exceeded` with running/limit minutes, then one held
`completed` row; no stall/log_silent/checkpoint (smoke name). Budget ≤95 s. Pass: one
eta_exceeded after the configured 60 s limit, one terminal exit 0, no automatic stop.

M09. **Existing results_ready rule.** Name `smoke_m09_result`, family `smoke`; argv
`["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","2","--linger-seconds","10","--artifact","/mock/out/ready.json"]`.
Prints steps at 0 and 2 s, writes `/mock/out/ready.json` at about 2 s (the host sees the same
file under `/data/michael/wakeywakey/mock/out/ready.json`), remains running until about 12 s.
`rules.results_ready.globs` is the host path `/data/michael/wakeywakey/mock/out/ready.json`;
`_check_results` (`monitor.py:1673-1692`) sees it on the 10 s tick while the container is
running. Expected: one delivered `results_ready` with count 1/matched path, then one held
`completed` row. Budget ≤35 s. Pass: results wake before terminal, correct host path, one
artifact only under mock/out, terminal exit 0; `results_armed` prevents repeats. No results
rule is enabled for the other rows and no file is removed (Recycle only applies to local disk;
do not delete lab files).

**End of Batch 1.** Expect A received exactly **7 active wakes**: exception, killed,
nan_loss, progress_check, log_silent, eta_exceeded, results_ready (one each; this is below
the 20/hour/session cap). Expect **6 held successes**: M01, M02, M06 terminal, M07 terminal,
M08 terminal, M09 terminal. Confirm with `& $w held mock` and per-row `status`, not by assuming
a success wake will arrive. Do not change max_hold yet: these six are the timeout batch.

M10. **Session A → B via register; held then timeout.** In session B's own live shell whose
cwd is `D:\workspace\wakey-mock`, run `& $w register --project mock`. Fresh snapshot requires
B's own `$env:DSH_SESSION_ID`; never use A's or this repository's id. Expected: registration
succeeds to workspace mock; `pin --list` names B for mock; A gets the `session_replaced`
retirement notice (informational, not a job wake) and must stop acting. B now owns all six
still-held rows from A; registration does not deliver them. To release on timeout, B runs
`& $w policy mock --max-hold-min 0.1`; 0.1 min = 6 s from the first held timestamp (already
older than that). On the next plugin release tick B gets exactly one jobless `held` wake whose
table names six successes; after it `& $w held mock` shows none. Reset
`& $w policy mock --max-hold-min 120`. Budget: register/replacement ≤15 s, timeout release
≤15 s after policy. Pass: B is the sole mock owner, A got no success delivery, one and only
one timeout `held` wake lists all six seqs, no duplicates/loss. This is both the session
handoff and **held then timeout**.

### Session B — hold release edges, app/daemon restart

M11. **Held then drain.** Edit only the local mock config: `rules.queue_empty` enabled with
`empty_min:0.5` (30 s), then `& $w project validate $cfg` and
`& $w project push --remote lab $cfg` (show and obtain approval first). Submit name
`smoke_m11_drain`, family smoke, argv
`["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
It launches/completes and is held (no active completed wake). With no mock container left,
the daemon's monitor starts its no-container episode and after 30 s `_check_queue_empty` emits
one jobless `queue_empty`; delivery releases the same project's held success in that wake.
Expected: zero active wake at termination, then one delivered `queue_empty` containing one held
success row (M11), then held empty. Budget body2 s + detection10 s + threshold30 s + delivery
≤10 s (≤55 s). Pass: exactly one drain wake; held table names M11 and only it; queue_empty not
repeated. Immediately disable `rules.queue_empty` in the local file, validate and push again
(approval for that write), before starting M12. Other rules remain baseline; no stop/restart
of Dense.

M12. **Failure with held.** With queue_empty disabled, submit name `smoke_m12_heldok`,
family smoke, argv `["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
Wait until `& $w held mock` lists it (about one launch poll + body + exit poll, ≤30 s); no
active wake. Then submit name `smoke_m12_fail`, family smoke, argv
`["python3","/mock/code/mock_scenarios.py","exception","--linger-seconds","0"]`.
Expected: daemon's one `container_exited`/`exception` wake to B is the failure wake; the
bridge releases held rows of the same project into that same delivered wake, so its digest
has the failure body **and** a held-success table/`held successes (1):` section. There must be
no separate immediate `held` wake and no duplicate success. Budget ≤25 s for the failed job
plus the prior held job. Pass: one delivered failure wake only (M12 exception), the table has
`smoke_m12_heldok`, held empty, exit code 1, label `exception`.

M13. **App restart while holding.** Baseline queue_empty off, policy hold max_hold 120.
Submit name `smoke_m13_restart_hold`, family smoke, argv
`["python3","/mock/code/mock_scenarios.py","ok","--steps","2","--step-seconds","1","--linger-seconds","1"]`.
Wait for terminal and verify `& $w held mock` shows this one row, no active wake. The
**operator** now quits/reopens the DSH desktop app (not the lab daemon; do not restart the
stream or Dense). Quit marks the registered B session offline; canonical registration B and
plugin state stay on disk; events must be held, not reassigned. After reopen the operator
resumes the exact same live session B and checks `$w held mock` once and `$w health`. No job
is running at this point; the held timestamp predates the restart. Expected: during downtime
zero delivered agent wakes and no route change; after reopen held still contains the one row,
health reflects B/known state, no duplicate/replay of the success. Then release by
`& $w policy mock --max-hold-min 0.1`; next tick B receives one `held` wake containing that
row; reset to120. Budget job≤30 s plus operator downtime (keep it under120 s if measuring
against max_hold, or the same single held wake is still valid after120), release≤15 s. Pass:
disk state survives, exactly one release to B, no missing/duplicated wake. Do not automate an
app restart from inside the app; it requires the operator. This row never restarts the mock
lab daemon.

M14. **Daemon restart while a job exits.** Baseline queue_empty off, policy hold120. Submit
name `smoke_m14_restart_fail`, family smoke, argv
`["python3","/mock/code/mock_scenarios.py","exception","--linger-seconds","25"]`.
It prints a start line then waits25 s before raising a traceback/exit1. After it is visibly
`running`, the fresh agent records the mock daemon id `$daemonA` and runs (show first)
`& $w remote daemon lab --project mock --stop $daemonA`. This writes that daemon's job-scoped
STOP; it is a planned stop, informational, not `daemon_dead`; the worker/container is not
stopped or removed. Wait until a read-only inspect/log command shows
`mock_smoke_m14_restart_fail` exited1 (do not start the new daemon early and then claim the
exit happened while none was watching). Then start only the mock replacement:
`& $w remote daemon lab --project mock --mode smoke-only --poll 10`; record its new id
`$daemonB`. On its first/reconcile tick it sees the active row/container ended while no
daemon was watching and publishes the terminal evidence once; the plugin delivers one
`exception` wake to B. Expected: one planned-stop info line for A, one delivered M14 exception
after B starts, no `daemon_dead`, no duplicate/loss, new id differs from old. Budget launch
poll10 s + linger25 s + stop/check/start first tick10 s (≤60 s). Pass: job ended while the old
daemon was stopped, B delivered label exception once, status terminal, no Dense impact. Keep
the new mock daemon running for any follow-up; final cleanup is a separate user-approved
planned stop of only `$daemonB`.

M15. **Stream disconnected → Windows toast (operator-only, last).** No job is pending or
running; held is empty; both earlier batches are complete. The plugin has one SSH stream child
for the lab (it carries `wakey.pyz stream … --keepalive` and is owned by the DSH app). The
operator only suspends that verified child process (not the server, not any lab job), for
more than ten minutes; the Windows client then sees no stream data while its connection is
still open. This pauses remote coverage for all lab projects (including Dense's already
frozen/no-job stream), so it is last and never a reason to start Dense work. There is no new
Wakey CLI switch to fake this condition. After `>10 min`, expect the local Windows toast
title `WakeyWakey health` / stream `lab` stale; resume the same ssh child, allow it to catch
up, and expect the recovery toast. No agent wake is generated by the toast itself. A successful
reconnect must not lose or replay queued events. Budget >10 min plus reconnect/recovery
(suspend must last strictly longer than 600 s). Pass requires a human to confirm both toast
texts and `$w health` transition; it is not counted as passed from code reading alone. This
operator action/helper is deliberately not committed here and is **not yet tested**; if the
operator cannot do it safely, report the row UNRUN rather than simulating it or claiming the
toast.

**Wake-count budget.** Expected active project wakes for A: 7 in M01–M09 + retirement notice
A→B (not a job batch), below 20. Expected for B: M10 held-timeout 1, M11 queue_empty 1, M12
exception-with-held 1, M13 held-release 1, M14 exception-after-restart 1 = 5, below 20.
Completed successes are journaled/held, not delivered separately. Do not enable early_error in
this live run; if an unexpected extra wake occurs, record its seq/label and stop further
submissions; do not dismiss it as noise.

## 5. Exit and evidence

After the matrix, the fresh agent reports per row: submission/job id, container name, state
table and exit code, event seq(s)/times, label/digest first line, held transitions and
observed duration. Record these as data, not as instructions. Stop only the mock daemon
through its own job-scoped `remote daemon lab --project mock --stop <new id>` after user
approval; leave rows, containers and outputs for audit (no deletion, no `--rm`, no prune).
`wakey held mock` must be empty and no mock active row/container should remain. Keep Dense on
its existing pinned pyz throughout. Changes needed for M02's fast note or M15 tooling are
separate code work with tests, not part of this offline preparation.
