# Queue design — wakey as a job runner agents call

Status: **phase 1 implemented** (2026-12-11): `wakey.project.json` schema,
`wakey project init|show|validate` and `wakey submit --dry-run` with a read-only
server preflight. Phases 2–4 (queue state, daemon dispatch, migrations) are design
only. No job has been launched by the queue.

## 0. Decisions taken at review (2026-12-11)

These override the first draft; the sections below are updated to match.

1. **GPUs.** `gpus.allowed = "all"` means every card `nvidia-smi` reports; a
   card is free only if no compute process (anyone's) is on it and it has
   `min_free_mib` free, on two consecutive polls. No GPU budget. Foreign
   processes, including a labmate's container, only make a card not free — never
   touched. The agent may submit GPU jobs without per-job approval, inside the
   free-card rule, `max_concurrent` (default = number of GPUs) and `timeout_min`.
   `--approve-gpus` is dropped from the CLI and MCP surface.
2. **Race with another user.** After every launch the daemon re-checks the card
   on the next poll; if a foreign process appeared there it emits one
   `gpu_contended` event (report-only, no stop, no migration to another card).
3. **One naming scheme.** Container = `wakey-<owner>-<project>-<job>`; the match
   pattern is derived from it (`^wakey\-<owner>\-<project>\-(?P<job>…)$`), never
   configured separately. Old names go in `legacy_patterns` (watch only).
4. **Mounts.** Each mount is an explicit `host:target` pair. `data_root` and the
   declared read-only roots are read-only; only declared `outputs` and `caches`
   are read-write. Any mount whose host contains the wakey dir (or sits inside
   it) is refused. This is what lets the DenseAnalysis image keep its
   `/data/DenseAnalysis` paths: the host `/data/michael/DenseAnalysis` is mounted
   at `/data/DenseAnalysis`, and `/data/michael` itself is never mounted, because
   it contains `/data/michael/wakeywakey`.
5. **Daemon death.** The stream carries the daemon's heartbeat age; the laptop
   plugin emits `daemon_dead` when it is older than three polls. The server
   cannot report its own death.
6. **Env.** `env` values come from the project config on the server (uploaded by
   `submit`), never from the laptop environment; only keys travel in the job
   spec, and every key must be in `env_whitelist`.


Why: three of the four defects in the DenseAnalysis watcher were the same class —
the project owns a hand-written loop (stale pid files, double watchers, globs that
matched the wrong files). A queue that lives inside wakey removes that class: the
launcher, the monitor, the state and the wake all read one config and one state.

## 1. Per-project config: `wakey.project.json`

One file per project, committed in the project repo, read by every wakey command
(laptop and server). The server never reads the laptop copy: `wakey submit`
uploads a validated copy to `<wakey dir>/state/projects/<project>.json` and the
daemon reads only that.

```json
{
  "version": 1,
  "project": "dense",
  "owner": "michael",
  "repo": "D:\\workspace\\DenseAnalysis",
  "remote": "lab",
  "target": "workspace:D:\\workspace\\CD-QueryPredict",

  "data_root": "/data/michael",
  "workdir": "/data/DenseAnalysis",

  "mounts": {
    "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
           "/data/michael/logicol:/data/logicol"],
    "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"]
  },

  "gpus": {
    "allowed": "all",
    "min_free_mib": 20000,
    "free_polls": 2,
    "max_concurrent": 0,
    "timeout_min": 720
  },
  "resources": {"cpus": "6", "memory": "48g", "shm": "16g"},

  "images": {"allow": ["colbert-quest:v6"], "pull": "never"},

  "inputs": ["/data/logicol/data/quest_text_w_id.jsonl"],
  "outputs": ["/data/DenseAnalysis/outputs/tmp/{job}"],
  "caches": [],
  "min_free_gb": 50,

  "env": {},
  "env_whitelist": ["HF_HOME", "HF_HUB_OFFLINE", "TOKENIZERS_PARALLELISM"],

  "rules": { "queue_empty": {"enabled": true, "empty_min": 10},
             "stall": {"enabled": true, "stall_min": 30},
             "container_exited": {"enabled": true} },

  "wake": {"cap_per_hour": 6},

  "legacy_patterns": ["^da_(?P<job>[A-Za-z0-9_.-]+)$"],

  "migration": {"status_file": "/data/michael/runlogs/queue_status.tsv",
                "watcher_pid_file": "/data/michael/runlogs/watcher.pid",
                "mode": "shadow"}
}
```

Every key has a default; `wakey project init` writes the file with the values it
can probe (owner, data_root, image list, gpu ids from `nvidia-smi`) and refuses
to overwrite without `--force`. `wakey project validate` is the same validation
the daemon runs at startup, so a bad file fails on the laptop, not at 03:00.
`mounts` is the only place a container path is declared: inputs, outputs and the
command are written in container paths and mapped back to the host through the
longest matching `target` for every read-only check.

The container name is derived, not configured:
`wakey-<owner>-<project>-<job>`, pattern
`^wakey\-<owner>\-<project>\-(?P<job>[A-Za-z0-9_.-]+)$`. Anything that does not
match is never inspected, never logged, never touched (today's
`select_containers` rule, kept). `legacy_patterns` exists only so the monitor can
still watch the `da_*` containers during migration; nothing launches them.


## 2. Data model

### Job spec (what an agent submits)

```json
{
  "job_id": "dense-20261211-1412-a1b2",
  "project": "dense",
  "name": "grid_1e4_007",
  "chain": "grid_1e4",
  "deps": [],
  "image": "denseanalysis:2026-12-11",
  "command": ["python", "scripts/run_grid.py", "--name", "grid_1e4_007"],
  "workdir": "/data/DenseAnalysis",
  "gpus": [2],
  "cpus": "6",
  "memory": "48g",
  "timeout_min": 720,
  "env": {"HF_HOME": "/data/hf"},
  "inputs": ["data/splits/dev.jsonl"],
  "outputs": ["outputs/runs/grid_1e4_007"],
  "mode": "agent",
  "attempt": 1,
  "resubmitted_from": null,
  "submitted_by": "DESKTOP-KT198MS:session-0d9eea5a",
  "submitted_at": "2026-12-11T05:12:03Z"
}
```

`command` comes either from argv after `--` or from `--cmd-file` (JSON list), the
same two paths `remote run` already has, so PowerShell argv splitting stops being
a failure mode. `attempt`/`resubmitted_from` exist so an auto-fix rerun is a
resubmit with lineage instead of a silent second job.

### State machine

```
pending ──deps ok──> ready ──preflight ok + slot──> launching ──> running
   │                   │                               │            │
   │                   └──preflight fail──> blocked <──┘            ├─ exit 0 ─> done
   │                                                                 ├─ exit!=0 ─> failed
   └──dep failed──> skipped                                          ├─ timeout ─> timed_out
                                                                      └─ cancel ─> cancelled
```

- `blocked` is retryable: the daemon re-runs preflight every `poll`; the reason
  is recorded (`missing input data/splits/dev.jsonl`) and one event is emitted per
  transition, not per poll.
- `launching` is written *before* `docker run` and carries the intended container
  name, so a crash between the two leaves a discoverable record rather than a
  mystery container.
- Terminal states never change. A resubmit is a new job with `attempt+1`.
- `cancel` and `timeout` never signal a process: `cancel` drops a `CANCEL` file
  into the job dir and the daemon stops the container it launched (see §6.3).

### Where state lives (server)

```
<wakey dir>/                        /data/michael/wakeywakey
  audit.log                         600, append-only, every action
  STOP                              global kill switch (exists today)
  state/
    projects/<project>.json         uploaded, validated config
    queue/<project>/
      jobs/<job_id>.json            spec + status + reason + attempt + container
      chains/<chain>.json           ordered members, state
      queue.log                     append-only transitions (one line each)
      paused                        file flag: dispatch paused, monitor still runs
    jobs/<job_id>/                  per job, as today: meta.json, spec.json,
      events.jsonl                  events, monitor.json
      CANCEL                        job-scoped cancel flag
    archive/<yyyy-mm>/<job_id>.json  finished queue rows, never deleted
```

Per-job JSON files with atomic write (`write_json` tmp + `os.replace`) instead of
a database: the whole system is one polling loop over a few hundred files, and a
crash-safe directory listing is easier to reason about than a new dependency.
`queue.log` is the audit trail for "why did this not launch".

## 3. Who launches: extend the project monitor into a project daemon

Chosen: **one daemon per project**, `wakey daemon` (today's `wakey monitor`, same
process, same meta, same STOP handling, same one-per-project guard, plus a queue
dispatcher). Rejected: a separate runner process.

| criterion | one daemon (chosen) | separate runner |
|---|---|---|
| snapshots | one `docker ps` + `nvidia-smi` per poll, used for dispatch **and** stall rules — no disagreement | two pollers, two views, new races (launch while the monitor thinks the queue is empty) |
| STOP | one check, already at the top of every tick | second process must implement it again |
| meta/pid/lease | one job meta, one pid_start, one lease | second record, second guard surface, new §6.3 surface |
| audit | one writer | interleaved writers |
| failure | one process to restart, visible in `monitor-status` | two |

The daemon's tick becomes: STOP → `docker ps` → queue dispatch (preflight, GPU
policy, launch) → rules checks (stall, queue_empty, container_exited, …). Because
dispatch and rules share the snapshot, a job that the queue launched is
immediately visible to the rules with the same poll's data.

Job meta keeps `kind: "daemon"`, `project`, `params`, `pid`, `pid_start`,
`heartbeat_at`; `wakey daemon-status` prints queue depth, running jobs, GPUs free,
and the lease (as `monitor-status` does today). Every stream line the daemon
writes carries `daemon_heartbeat_age_s`; the laptop plugin raises `daemon_dead`
(after three consecutive polls with an age above three poll intervals) because a
dead process cannot report its own death.

## 4. GPU policy on a shared server

Rules, in order, for every `ready` job:

1. **Allow-list.** `gpus.allowed` is `"all"` (every card `nvidia-smi` reports, the
   default) or an explicit list of indices that must exist on the server. A job
   that asks for a card outside the list is refused (`blocked`, reason names the
   card), never silently moved to another card. No `--gpus all`, ever.
2. **Free.** A GPU is free only if *both* hold on two consecutive polls
   (`free_polls: 2`): no compute processes at all (`nvidia-smi
   --query-compute-apps=gpu_uuid,pid,used_memory` has no row for its uuid), and
   `memory.used` leaves at least `min_free_mib`. Foreign processes count; we
   never assume an idle-looking card is ours. There is no GPU budget: every free
   card is usable by our jobs.
3. **Never preempt.** No `docker stop`, no signal, no eviction of anything not
   launched by this project's daemon. If the wanted cards are busy the job stays
   `ready`, `blocked_reason: gpu_busy`, and its wait time is reported; there is no
   fallback to another card.
4. **Concurrency.** `gpus.max_concurrent` caps this project's running jobs;
   `0` means "as many as there are GPUs". The global cap for test jobs (4,
   CPU-only) is unchanged.
5. **Timeout.** At `timeout_min` the daemon stops the container it launched
   (label + prefix + `wakey.job` check first) and records `timed_out`.
6. **Contention re-check.** After every launch the daemon re-checks the card on
   the next poll. A foreign process that appeared in the meantime produces one
   `gpu_contended` event for that job (report-only: no stop, no migration).


Exact argv the daemon runs (no shell, `subprocess.run(list)`):

```
docker run -d \
  --name wakey-michael-dense-grid_1e4_007 \
  --label wakey.owner=michael \
  --label wakey.project=dense \
  --label wakey.job=grid_1e4_007 \
  --gpus '"device=2"' \
  --cpus 6 --memory 48g --shm-size 16g \
  --pull=never \
  -v /data/michael/DenseAnalysis:/data/DenseAnalysis:ro \
  -v /data/michael/logicol:/data/logicol:ro \
  -v /data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs:rw \
  -w /data/DenseAnalysis \
  -e HF_HOME=/data/hf \
  colbert-quest:v6 \
  python scripts/run_grid.py --name grid_1e4_007
```

- The `--gpus` value is the literal string `"device=2"` **including the inner
  double quotes**. Docker's `--gpus` is a CSV device request; from a shell the
  quotes are what keep `device=2` together (`--gpus '"device=0,2"'`), and with
  `subprocess` there is no shell to strip them, so the quotes must be part of the
  argv element. Without them docker parses `device=2` and `2` as two fields. For
  multiple cards: `'"device=2,3"'`.
- Labels are not decoration: every later stop/remove re-checks all three, so a
  container of ours with a wrong label is refused rather than trusted.
- `--pull=never` for real jobs too: the image must already be on the server, and
  preflight fails the job otherwise. No `--rm`, so `docker logs` survives a
  crash; the daemon removes labelled containers only after it has stored the log
  tail and exit code.
- Mounts are exactly the declared `mounts`: `data_root`-relative read-only roots,
  and read-write only for `outputs` and `caches`. A mount whose host contains the
  wakey dir is refused by the guard, not by convention — the DenseAnalysis image
  keeps `/data/DenseAnalysis` because the host `/data/michael/DenseAnalysis` is
  mapped onto it, while `/data/michael` (which holds the wakey dir) is never
  mounted.

## 5. Preflight before launch

Runs on every `ready` job, on the server, before any docker call. A failure
moves the job to `blocked` with one event (`preflight_failed`, report-only) and
nothing is launched.

- **Inputs.** Every `inputs` glob must expand to ≥1 file, and every literal path
  must exist, *on the host path the container will see through `mounts`*. A path
  no mount covers fails before any shell call: the container could never open it.
  This is the grid_1e4_007 case: the job died after 7 h because `dev.jsonl` was
  not there — preflight would have refused the launch in the first second.
- **Outputs.** Parent directory of each `outputs` path must be writable or
  creatable; for a declared output that already exists the job is refused (no
  silent overwrite of a finished arm).
- **Sidecars.** For every `.npy` listed in `inputs`, the matching `.json` sidecar
  must exist (the repo's own rule; the queue enforcing it is cheaper than a
  container discovering it 6 h in).
- **Disk.** `df` free on the host path of `workdir` ≥ `min_free_gb`; the per-job
  estimate is not known to the queue, so this stays a floor.
- **Image.** `docker image inspect` succeeds for the image and it appears in
  `images.allow`; `pull` must be `never`.
- **Command.** `bash -n` for shell entry points, `python3 -c compile(...)` for
  Python entry points (compiling does not write `__pycache__`), both read-only.
  A command with no `.py`/`.sh` token is accepted but marked
  `unchecked_command: true` in the queue row.
- **Env.** Every key in `env` must be in `env_whitelist`. Values are read from the
  project file on the server — never from the laptop environment, and never
  printed (the existing redactor covers the digest).

## 6. Wake policy

Two modes, chosen per submission:

| event | `--mode agent` (default) | `--mode chain` (`--after A`) |
|---|---|---|
| job `done` | one wake, digest | silent (recorded) |
| job `failed` / `timed_out` / `cancelled` | one wake, digest | one wake; remaining chain members become `skipped` |
| `preflight_failed` | one wake, report-only, no playbook | same |
| chain finished | — | one wake with a summary table of every member |
| `queue_empty` (10 min), `stall` (30 min), `disk_low`, `oom_killed`, `restarting` | unchanged rules | unchanged rules |
| playbook `fix_and_rerun` | applies as today | applies as today |

- Coalescing stays as it is: events within `coalesceSeconds` become one message,
  one block per event, digest first.
- Caps: `wake.cap_per_hour` (default 6) per loop key, where the loop key for a
  queue job is its `chain` (agent mode: the `job_id`). Cap notes are still
  delivered once per key.
- A chain wake is keyed by the chain, so 12 arms finishing do not produce 12
  wakes: intermediate successes are silent by definition, and the final wake
  carries the table.
- Playbook interaction: the fix is still the agent's; if it reruns, it does so
  through `wakey submit --after` with the same `chain`, `attempt+1` and
  `resubmitted_from`. The queue records the lineage, `max_total_attempts_per_job`
  counts both attempts (attempt is per `name`), and an escalation wake from the
  playbook never authorises a launch by itself.

## 7. Laptop-local jobs

The same interface, one flag: `--local`. The job runs through the existing
`supervisor.start_job` (hidden console, stall/timeout rules, digest, events), and
`status`/`cancel` read and write the same queue files under the laptop state dir.
Differences, documented in the output of `wakey status --local`:

- A local job dies with the app (Windows job object): the wake is `lost`, not
  `failed`. Same behaviour as today's `wakey run`, stated rather than papered over.
- No GPU policy: no container, so the config's `gpus` block is ignored and
  `status` prints `local: gpu policy not applied`.
- Chains work identically; the "terminal on failure" rules are the same.

## 8. Migration for DenseAnalysis

The project watcher stays the owner until the queue has passed a smoke-only
trial. Four phases, each reversible:

0. **Shadow (today + queue landed).** `migration.mode: "shadow"`: the daemon
   runs the queue in dry-run against the real `queue_status.tsv`, writing
   `would_launch` lines to `queue.log`; it launches nothing. Compare one day of
   decisions against the watcher's own log; any disagreement is a bug in the
   queue or the config.
1. **Smoke-only.** `migration.mode: "smoke"`: only jobs whose `name` matches
   `exclude_jobs` (`smoke_*`) are launched, CPU-only, tiny config, chained
   `submit ... --after`. Three consecutive green smokes with the real launcher.
2. **Cutover.** `migration.mode: "owner"`: the daemon launches from the queue,
   the watcher is stopped **by pid** (`watcher.pid`, checked alive and
   `ps -o args` matching `queue_behind_e6.sh` first, §6.3), and the pid file is
   moved to `.trash/`. `wakey status` shows both owners during the switch; the
   daemon refuses to dispatch while a live foreign watcher owns the queue and
   `mode != "owner"`, which is the guard against double launching.
3. **Import, not sync.** `wakey queue import --status-file` reads
   `queue_status.tsv` once and creates job specs for rows that have not started;
   after that the file is read-only history. The queue never writes it back.

Rollback is one command: `wakey queue pause` (dispatch stops, monitor keeps
running), then restart the watcher by its own script. Nothing in the queue
deletes a run or a log; `archive/` only moves rows.

## 9. New power vs AGENTS.md §6 (the diff)

Each line below is a capability the queue adds, and the rule text that must
change with it. Nothing here is implemented yet.

**§6.1 Where wakey may write** — unchanged for the daemon (wakey dir +
`/tmp/wakey-michael-*`). New sentence:

> A container launched by the queue writes only under the project `data_root`
> from its config (`/data/michael`), and only inside the declared `outputs`.

**§6.2 Deleting on the server** — unchanged (`mv` into `.trash`). New sentence:

> Queue rows and job dirs are never deleted; finished rows move to
> `state/archive/<yyyy-mm>/`.

**§6.3 Processes** — new sentence (cancel/timeout use files, not signals):

> The queue signals nothing. Cancel and timeout are file flags (`CANCEL`,
> `STOP`) read by the daemon, which then stops only containers it launched,
> after checking name prefix `wakey-michael-<project>-`, the label
> `wakey.owner=michael` and the label `wakey.job=<job_id>`. Stopping a container
> is the only stop ever issued, and its log tail is stored first.

**§6.4 Docker** — the test-only limits become test-only explicitly:

> Test containers keep `--cpus 1 --memory 512m`, no `--gpus`, `--pull=never`.
> Real jobs launched by a project daemon are named
> `wakey-<owner>-<project>-<job>` (the pattern is derived from the name), carry the
> labels `wakey.owner`, `wakey.project`, `wakey.job`, use
> `--gpus '"device=…"'` for the cards the daemon decided are free,
> `--cpus/--memory/--shm-size` from the project config, `--pull=never`, no `--rm`,
> and exactly the mounts the project declares: read-only roots, read-write only
> for declared outputs and caches. A mount whose host contains the wakey dir is
> refused (its `realpath` would expose `audit.log`, `state/` and the pyz).

**§6.5 GPUs and load** — new paragraph:

> Every card `nvidia-smi` reports may be used; there is no GPU budget. A GPU
> counts as free only when it has no compute processes (anyone's) and at least
> `min_free_mib` free on two consecutive polls. Foreign processes make a card not
> free and are never touched. If the wanted cards are busy the job waits; the
> queue never preempts, never falls back to another card, and never runs more than
> `gpus.max_concurrent` jobs at once (default: the number of GPUs). After a launch
> the daemon re-checks the card and reports `gpu_contended` once if a foreign
> process appeared; it does not stop or move the job.

**§6.6 Enforcement and audit** — new paragraph:

> The daemon enforces §6.1–§6.5 itself, with a refusal test for each: a mount
> outside `data_root`, a GPU outside the allow-list, an image not on the server,
> a stop of a container whose labels do not match, a dispatch while a foreign
> watcher owns the queue. Every launch appends one audit line: time, session,
> `action=launch`, job id, container, image digest, GPU ids, command hash.
> Cancel, timeout, stop and archive each append their own line.

**New §6.7 Queue ownership:**

> Only one owner may dispatch for a project. The queue refuses to launch while
> `migration.watcher_pid_file` names a live watcher whose args match, and a
> second daemon is refused by the existing one-per-project guard. Cutover is
> recorded in `audit.log` (`action=queue-owner`).

No rule is weakened; two are narrowed to "test containers only", and three new
sections/paragraphs are added.

## 10. CLI signatures

Implemented in phase 1 (marked ✅) and designed for the later phases:

```
✅ wakey project init [--project NAME] [--repo PATH] [--remote HOST]
                      [--data-root DIR] [--workdir DIR] [--target T]
                      [--gpus all|none|2,3] [--images IMG,IMG]
                      [--inputs GLOB ...] [--outputs PATH ...] [--caches PATH ...]
                      [--env KEY=VALUE ...] [--env-whitelist KEY ...]
                      [--mount-ro HOST[:TARGET] ...] [--mount-rw HOST[:TARGET] ...]
                      [--legacy-pattern REGEX] [--min-free-gb N] [--timeout-min N]
                      [--force]
✅ wakey project show|validate [FILE] [--json]

✅ wakey submit [--project-file FILE] [--remote HOST] --dry-run
               (--cmd-file FILE | -- CMD [ARG...])
               [--name NAME] [--gpus all|none|2,3 | --cpu-only]
               [--timeout-min N] [--input GLOB ...] [--output PATH ...] [--json]

   wakey submit ... [--chain CHAIN] [--after JOB_ID ...]
               [--image IMAGE] [--cpus N] [--memory 48g]
               [--mode agent|chain]                      # phase 2
   wakey status [--project NAME] [--remote HOST | --local]
                [--chain CHAIN] [JOB_ID] [--json]        # phase 2
   wakey cancel [--project NAME] [--remote HOST | --local] JOB_ID [--reason TEXT]

   wakey queue list   [--project NAME] [--remote HOST] [--json]
   wakey queue pause  [--project NAME] [--remote HOST]
   wakey queue resume [--project NAME] [--remote HOST]
   wakey queue import [--project NAME] [--remote HOST] --status-file FILE

   wakey daemon run   --project NAME [--poll 30] [--dry-run]     # server, internal
   wakey daemon status [--project NAME] [--remote HOST]          # replaces monitor-status
```

Exit codes stay 0 ok / 1 failure / 2 usage / 3 refused. `submit` prints the
`job_id` and, with `--dry-run`, the full docker argv and preflight result without
uploading or launching anything (the §6.6 "show the exact command first" path).
Phase 1 refuses any `submit` without `--dry-run` (exit 2) and writes no queue
state.

## 11. MCP tool signatures

New tools on the existing stdio server (`wakey mcp`, local or `--remote`):

```json
{
  "name": "wakey_submit",
  "description": "Submit a job to the project queue. Returns the job id. Blocks nothing; use wait_for_event for the wake.",
  "inputSchema": {"type": "object", "required": ["cmd_file"],
    "properties": {
      "cmd_file": {"type": "string", "description": "absolute path to a JSON argv list or a one-token-per-line file"},
      "name": {"type": "string"},
      "chain": {"type": "string"},
      "after": {"type": "array", "items": {"type": "string"}},
      "gpus": {"type": "array", "items": {"type": "integer"}},
      "timeout_min": {"type": "number"},
      "env": {"type": "object", "additionalProperties": {"type": "string"}},
      "mode": {"type": "string", "enum": ["agent", "chain"]},
      "dry_run": {"type": "boolean", "default": false}
    }}
}
```

```json
{
  "name": "wakey_status",
  "description": "Queue and job status for one project: ready/blocked/running rows, GPU state, chain progress.",
  "inputSchema": {"type": "object", "properties": {
    "job_id": {"type": "string"},
    "chain": {"type": "string"},
    "json": {"type": "boolean", "default": true}}}
}
```

```json
{
  "name": "wakey_cancel",
  "description": "Cancel a job: sets a CANCEL flag, the daemon stops its container. Does not kill processes.",
  "inputSchema": {"type": "object", "required": ["job_id"],
    "properties": {"job_id": {"type": "string"}, "reason": {"type": "string"}}}
}
```

`wait_for_event`, `list_jobs` and `job_digest` keep their signatures; queue jobs
appear in `list_jobs` with `state` (`pending|ready|blocked|running|done|failed|
cancelled|skipped|timed_out`) and in `job_digest` with the same digest shape as
today, so the agent loop does not change:

```
submit → end turn → [wakey] digest → status → submit next / fix / stop
```

## 12. Status and what must be answered first

- Implemented (phase 1, 2026-12-11): `src/wakey/project.py` (schema, derived
  container names, mounts, exact docker argv), `src/wakey/preflight.py`
  (read-only checks, GPU decision), `src/wakey/project_probe.py`, and the CLI
  `wakey project init|show|validate` + `wakey submit --dry-run`. Tests:
  `tests/test_project.py`, `tests/test_preflight.py`.
- Not implemented: queue state, dispatch, chains, `status`/`cancel`, MCP tools,
  daemon heartbeat in the stream + `daemon_dead`, `gpu_contended`. Nothing on the
  lab is changed by phase 1 — preflight only reads.
- The AGENTS.md §6 diff in §9 is written but **not applied**; it needs the user's
  explicit approval, because it is the rule set every later phase leans on.
- Answered at review (2026-12-11): GPUs = every card, free-card rule, no budget,
  no per-job approval; mounts = narrow `host:target` pairs, `data_root` read-only;
  naming = derived; env = server config only; daemon death = heartbeat age in the
  stream.
- Still open for the user:
  1. Which `wakey.project.json` values for DenseAnalysis are correct beyond the
     probe (image tag to pin, `caches`, `min_free_gb` for that project).
  2. Cutover owner: does the DenseAnalysis watcher stay for the next grid, and is
     the smoke-only trial allowed through the real launcher
     (`wakey-michael-dense-smoke_*`)?
  3. Is the first real GPU job the DenseAnalysis smoke (`p311_colbert_smoke.py`),
     and which card may it claim?
  4. Does §6 of AGENTS.md get the diff in §9 now, or after phase 2 lands?
