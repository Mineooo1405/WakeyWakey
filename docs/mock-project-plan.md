# Mock project plan (report-only)

Status: **plan only, 2026-12-21**. Nothing in this document has been created on the lab, run
on a GPU, or deployed. DenseAnalysis is frozen; do not restart the app/daemon or change its
files, pins, queue or cards for a mock test. Every wake produced by the mock project is
report-only: no playbook rerun, no stop/restart, no queue or pin change. A misrouted wake is
reported by seq only.

## 1. Project and workspace

- Project name: `mock`; laptop workspace: its own `D:\WakeyWakey\.tmp\mock-workspace\` (ignored
  test data, not `D:\workspace\DenseAnalysis`). The project file lives in that workspace;
  registration from any other cwd must be refused.
- Container prefix: `mock_` (never `da_`). Every container also carries `wakey.owner=michael`,
  `wakey.project=mock`, `wakey.job=<job_id>`. Name-regex for its monitor is `^mock_`, plus the
  same exact label checks; `da_*`, `wakey-michael-*` and labmates' containers are out of scope.
- Server-side scratch root, if approved later: a new `/tmp/wakey-michael-mock/` tree, with
  separate config/log/output directories. It must not mount `/data/michael/DenseAnalysis`,
  its model/cache directories, `/data/michael/wakeywakey`, or `/data/michael` itself. No
  DenseAnalysis artefact is an input to the mock.
- Families: `smoke` (CPU protocol container already supported by smoke-only) and tiny CPU
  `mockcpu` jobs; one separately approved `mockgpu` family/card for the single GPU case.
  Shorten durations/thresholds only inside the mock project's config so the test is bounded;
  record every override. Defaults remain the reference for exact-boundary unit tests.
- Approval record before a real launch: user, date/message, allowed image IDs (existing on the
  server, `--pull=never`), allowed cards, exact command config hash, resource limits, timeout,
  expected minutes/card-hours. The user, not an agent, records the GPU plan approval.
- The launcher for CPU jobs is one project-scoped watcher registered under the mock project's
  own paths. It uses the real dry-run, status table and per-job log rules; no host-side chain,
  no extra Dense watcher, no `--rm`. Mock daemons use their own home/state and cannot dispatch
  Dense rows. While the mock protocol is being built, synthetic/unit tests use fake clock,
  Docker and GPU state and launch nothing.

## 2. Small mock script

Proposed `mock_worker.py` (stdlib; runs unchanged in the approved image): `--mode`, `--steps`
(default 8), `--step-seconds`, `--run-seconds`, optional `--out`; each progress line has the
standard shape `WAKEY step=N total=T loss=X`. It flushes every line. No real training/data.
The controller can tell it to:

| mode | behaviour | expected signal |
| --- | --- | --- |
| `ok` | print steps, write a small sentinel artefact, exit 0 | `container_exited` completed |
| `too_fast` | exit 0 in far less than the family's expected time | completed plus digest note `finished too fast`; this is a note, not a separate rule |
| `exception` | raise a normal Python exception with traceback | `early_error`, then non-zero exit/label `exception` |
| `exit137` | terminate itself with SIGKILL (Docker reports exit 137, not OOMKilled) | killed, never `unknown_failure`; Docker OOMKilled is a separate synthetic case |
| `nan` | print finite progress, then a NaN loss line | `early_error`/`nan_loss`; verify label and that the trend says NaN |
| `silent` | print startup, then keep the process alive without output | CPU `log_silent`; real GPU `stall` only on the one mapped card at 0% utilisation |
| `long` | keep emitting slow standard progress lines for a bounded time | `progress_check`, queue/held/restart/churn tests; never an unbounded run |
| optional `missing_file` / `import_error` / `shape_mismatch` | fail in the matching way | label matches, no blind retry |

For controlled cases the watcher explicitly sets the job name/family and records the row in
its own status table/log dir before removing anything. The script does not fake Docker events;
the independent classifier/monitor consumes real exit/log/inspect evidence. `oom_killed` is
tested with inspect evidence `OOMKilled=true`, not by claiming SIGKILL was OOM. `results_ready`
is tested by the `ok` job writing a file under the mock's own results glob; that rule is off
for other cases.

## 3. Suggested test matrix

`unit` below means deterministic offline fake-clock/fake-Docker tests (many already exist);
`CPU` means a tiny real local/lab protocol job after the freeze and deployment approval;
`GPU` means the one approved small card job. Every live case uses the mock route/session and
checks receipt time against event/log time.

| area | case and expected result | level |
| --- | --- | --- |
| normal exit | `ok` produces one completed digest with artefacts/log tail; no early error | CPU + unit |
| fast exit | `too_fast` is completed with the too-fast warning in the same event; not a second wake | CPU + unit |
| exceptions | normal traceback => exception; exit137 no OOM => killed; OOMKilled evidence => oom_killed | CPU for first two; unit for OOM |
| error classification | import_error, missing_file, hf_offline_cache_miss, cuda_error, shape_mismatch, nan_loss, unknown_failure map to their exact labels; playbooks are report-only for mock | unit; CPU script for implementable ones |
| `container_exited` | every terminal code above closes exactly once, including missing container via status row/die event; first digest line includes the label | CPU + unit |
| `early_error` | traceback/NaN appears while running, fires once, does not duplicate the exit wake | CPU + unit |
| `progress_check` | standard `WAKEY step=... total=... loss=...` without a custom regex reaches threshold, reports percent/ETA/loss; old persisted `checkpoint` still renders; no stop action | CPU + unit |
| `log_silent` | CPU silent job exceeds short mock threshold, fires once; new log line re-arms | CPU + unit |
| `stall` | only the one small GPU job mapped to the approved card; no new log and GPU utilisation 0 for the threshold; CPU jobs never emit stall | GPU + unit |
| `queue_empty` | with the mock watcher drained and no mock containers, one project wake after threshold; a still-running mock container prevents it | CPU + unit |
| `watcher_dead` | fake/mock watcher pid exits while heartbeat is stale and not drained => report only; fresh heartbeat/planned stop distinction | unit, optional controlled CPU |
| `daemon_dead` | stop only a mock daemon's heartbeat (never Dense's); plugin alerts once after stale polls; planned stop is informational | unit/optional CPU control |
| `eta_exceeded` | mock run passes `expected_min * factor`; one wake; re-arm only when the episode ends | CPU tiny threshold + unit |
| `disk_low` / `restarting` | threshold probe / restarting episode with fake shell/clock; never fill or modify the shared disk | unit only |
| `results_ready` | `ok` writes expected sentinel under the mock output glob -> one results wake with path | CPU + unit |
| `lost` / `timeout` | local supervisor disappears / wall ceiling reached, reported once; do not act automatically | unit + small bounded CPU |
| `gpu_contended` | post-launch card check notices a new foreign process once; job is not moved, preempted or stopped | unit, then the one approved GPU stage |
| held batch | policy successes=hold: several completed CPU jobs arrive; no individual active wakes; one released digest lists each job/seq | CPU + plugin fixture |
| held + failure | a failure while successes are held releases failures normally and attaches held successes of the same project | unit + CPU |
| held timeout | no drain/failure, `max_hold_min` elapses -> one release, no duplicate | plugin fake clock + bounded CPU |
| redeliver | `wakey redeliver --session X` targets only X and does not release held successes or move the project pin | unit/CPU control |
| queue drain | mock watcher writes drained/`queue_empty`; held successes release once in the same project wake | CPU + unit |
| restart during hold | plugin state is closed/reloaded with a held batch persisted; after DSH comes back the batch is still held, then releases once on drain/timeout/failure; no lost/duplicate rows | plugin restart fixture, later live mock only |
| self-registration | two live sessions in the mock cwd register; newest takes the route and old gets a replacement notice; wakes say `to: <new id>` | CPU two-session mock |
| invalid registration | wrong/non-live session id, other workspace/cwd, missing snapshot/cwd, retired session reopened are refused or require the explicit rule; no route move | unit + mock CLI |
| misrouted delivery | event for old/wrong workspace or own WakeyWakey session is refused/held, not noted, applied or delivered; report seq only | unit/plugin + live mock refusal |
| session churn | register A -> B -> A(open again with fresh snapshot) around held jobs; only current route receives active wakes, old route only retire notice | CPU mock |

Every RULE_ORDER entry (`queue_empty`, `stall`, `log_silent`, `watcher_dead`, `eta_exceeded`,
`early_error`, `disk_low`, `oom_killed`, `restarting`, `container_exited`, `results_ready`) has
its own case above. `daemon_dead`, held/release, lost/timeout and gpu_contended cover the
plugin/supervisor wakes in addition to labels. Rule defaults not safe to trigger on the shared
lab stay synthetic; that is deliberate, not a skipped failure.

## 4. CPU versus the one small GPU job

- **CPU, real and bounded:** all successful/fast/exception/exit137/NaN jobs, standard progress
  lines, CPU silent/log_silent, queue drain, held batches/timeout/failure, restart-during-hold,
  registration/session churn/redelivery, results_ready and the ordinary monitor/queue path.
  Use the already-existing small CPU image, one core/memory limits from the mock config;
  containers stay under three minutes except the explicitly bounded long mode. No GPU env or
  card claim is set.
- **One small GPU job, later and separately approved:** a short `mockgpu` job on one user-named
  card, mapped with `--gpus '"device=N"'`, enough to obtain real inspect GPU mappings and
  utilisation. Only this job can exercise the real `stall` rule: CPU-only containers are
  intentionally ignored by stall (they use log_silent). Keep it tiny and idle only for the
  mock threshold; no foreign process is touched. Stop after that one case. Everything else
  stays CPU or synthetic. If no card/approval is available, leave real stall pending and
  report that limitation.
- **Synthetic only:** OOMKilled evidence, disk_low, actual node restarting, lost/timeout timing
  edges and cap arithmetic use fake state so the shared machine is never stressed.

## 5. Lab guardrails

- Freeze first: no upload, new project registration, container, monitor or daemon until the
  user says DenseAnalysis is done and approves one-go deployment. No app restart until plugin
  changes are ready and the user permits it.
- Separate workspace/prefix/paths/state as above; no Dense file or card is touched. Real
  containers are only `mock_*` with all three owner/project/job labels and the allowed image
  ID; `--pull=never`, no `--rm`, logs/status saved before removal. No `rm`, no shared cache
  changes, no host loops/chains, no sudo/package installs, no crontab edits.
- Before every real family launch: dry-run exact argv, inputs/mounts writable, image/script
  syntax, disk headroom, two consecutive free polls with zero compute processes, allowed card
  list and approved config hash. Never preempt/fall back. On contention record `gpu_contended`
  once and do not stop/move the job.
- Audit every launch/refuse/cancel/queue-owner action in the mock audit log; STOP in mock
  directories only stops mock work. Wake caps still apply; enough spacing or one dedicated
  test session avoids exhausting the normal session without changing its caps. All output is
  under the mock workspace/root. No report drift: verify every artifact sha256 first.

## 6. What live GPU mode still needs before mock can use wakey_submit

Today `wakey_submit` can validate the plan and write a remote queue row, but there is no real
GPU dispatcher: `Daemon.MODES`/CLI accept shadow and smoke-only only; `_decide` marks a GPU
row `would_launch`; `_launch` refuses non-`smoke`, any GPU reservation or non-`smoke_` name,
and uses smoke-only limits/workdir. Before the mock can submit a GPU job and drop its watcher,
the following must be implemented, tested offline, approved, then enabled for project `mock`
first:

1. A reachable owner/live daemon mode, gated by project selection (so enabling mock cannot
   dispatch Dense). It must acquire queue ownership only after the external watcher pid/cron
   checks are clear and append `queue-owner`; one daemon per mock project/home.
2. A general launch path in place of the smoke-only refusal: configured family/image allowlist,
   exact digest/image ID, ro/rw/rw_by_family mounts, workdir, CPU/memory/shm, env whitelist,
   row command, configured labels/name, `--pull=never`, no `--rm`, owned persistent log path,
   and `--gpus '"device=..."'` only for the reserved allowed set.
3. Plan/preflight enforcement immediately before dispatch: user-only plan approval with family,
   command hash, exact card set, seeds/card-hours; disk/input/image/mount/script checks; no
   foreign compute process on two polls; `max_concurrent`/multi-card atomic reservation and one
   post-launch contention check.
4. Real lifecycle and crash/restart recovery: persist container ID and argv, adopt/reconcile
   own live rows, save exit/log/oom evidence before any guarded removal, release reservations
   only at terminal, close timeout/cancel through safe flags and labels. The current stop /
   remove helpers are smoke-prefix-limited; they need real-job equivalents that still refuse
   foreign or mislabelled containers. CPU-only mock rows can use the same path, no GPU.
5. End-to-end watcher-equivalence proof on the mock project: dry-run and plan log, one tiny
   CPU submitted job through ready -> running -> completed -> held/released wake, restart
   during a held batch, then the single approved GPU job (including stall or a bounded clean
   completion) and audit/artefact/log hashes. Only after that evidence can the mock watcher be
   retired; Dense cutover remains a separate explicit user decision.
