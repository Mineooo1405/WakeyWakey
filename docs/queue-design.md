# Queue design — wakey as a job runner agents call

Status: **phase 1 implemented** (2026-12-11), **schema v2 after the DenseAnalysis
review**. Implemented: `wakey.project.json` v2, `wakey project init|show|validate|
set|approve`, and `wakey submit --dry-run` with a read-only server preflight.
Phases 2–4 (queue state, daemon dispatch, migrations) are design only. No job has
been launched by the queue; nothing on the lab was changed by phase 1.

This file merges the design with the review by the paper-side agent
(`queue-design_review_dense.md`, 2026-12-11). Where the review and the user's
decisions differ, the decisions below win; §15 lists the review's `[verify]`
items that only the DenseAnalysis agent can fill.

## 0. Decisions at review (2026-12-11)

1. **GPU approval is plan-level.** An approved plan = job family + config hash +
   seeds + card-hour estimate, approved by the user (time and approval text
   recorded in the project file). A GPU `submit` must reference an approved plan
   whose config hash matches, else it exits 3 with the reason. CPU-only smoke
   needs no plan. This replaces both per-job approval and a session-wide
   `--approve-gpus`. AGENTS.md §9/§10 must change to plan-level approval at
   cutover (§12).
2. **GPUs.** `allowed` = `[0, 1, 2, 3]` (four RTX 3090, 24,576 MiB). A card is
   free only if it has no compute process (anyone's) and at least 23,000 MiB free,
   on two consecutive polls. A multi-card job reserves the whole set at once, and
   the reservation is written to state before the next job is considered in the
   same tick. No GPU budget, no preemption, no fallback card, no `--gpus all`.
3. **Mounts are per directory, never `data_root` as a whole** — `/data/michael`
   contains `/data/michael/wakeywakey`, so mounting it would put `audit.log`,
   `state/` and the pyz inside a job container. For DenseAnalysis:
   `/data/michael/DenseAnalysis:/data/DenseAnalysis:rw`,
   `/data/michael/logicol:/data/logicol:ro`, `/data/michael/.hf_cache:/hf:ro`
   (read-write only for the cache-population job of the `hf_offline_cache_miss`
   playbook). The wakey-dir refusal is enforced, not conventional.
4. **Container naming is a per-project input, never derived or hard-coded.**
   `container.prefix` is required at `project init`; name = prefix + job. The
   match pattern for the monitor and the daemon is `^<escaped prefix>` plus each
   `legacy_patterns` entry, nothing else. `wakey project set container.prefix NEW`
   moves the old prefix into `legacy_patterns`, so a rename keeps old containers
   visible. DenseAnalysis uses `da_`, so the watcher and the live monitor keep
   matching unchanged; queue containers are identified by their `wakey.*` labels.
5. **Cron is the user's to edit.** wakey never edits crontab (§6.1). At cutover
   the checklist prints the exact cron line to disable; the daemon refuses to
   become owner while `watcher_guard.sh` is still in michael's crontab (read-only
   `crontab -l` check).
6. **Root-owned outputs are a known limit.** Job containers run as root, so
   `michael` cannot `.trash` their files from the host. `.trash` moves of job
   outputs go through a labelled helper container; `--user` is added per image
   only after the DenseAnalysis agent verifies the image tolerates it (§15).
7. **One cpu/memory policy per project, and none for DenseAnalysis yet.** No
   `--cpus`/`--memory` until measured: the ColBERT PLAID k-means held 26.4 M
   points on CPU for 2 h, and a 48 GB cap may kill it. `resources` stays empty
   for dense.
8. **Drained is not dead.** A queue with nothing pending is a normal end state;
   `daemon status` says `drained`, it does not wake anyone as a failure.
9. **Liveness never uses `pgrep -f`** (the D-225 lesson: it matched its own
   shell). Use `ps -p PID -o args=` with a bracket pattern plus `kill -0`.

Why the queue exists: three of the four defects in the DenseAnalysis watcher were
the same class — the project owns a hand-written loop (stale pid files, double
watchers, globs matching the wrong files). A queue inside wakey removes that
class: launcher, monitor, state and wake read one config and one state.

## 1. Per-project config: `wakey.project.json` (schema v2)

One file per project, committed in the project repo, read by every wakey command
(laptop and server). The server never reads the laptop copy: `submit` uploads a
validated copy to `<wakey dir>/state/projects/<project>.json`, and the daemon
reads only that.

```json
{
  "version": 2,
  "project": "dense",
  "owner": "michael",
  "remote": "lab",
  "repo": "D:\\workspace\\DenseAnalysis",
  "target": "workspace:D:\\workspace\\CD-QueryPredict",

  "data_root": "/data/michael",
  "workdir": "/data/DenseAnalysis",

  "container": {
    "prefix": "da_",
    "legacy_patterns": []
  },

  "mounts": {
    "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
           "/data/michael/logicol:/data/logicol",
           "/data/michael/.hf_cache:/hf"],
    "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    "rw_by_family": {"hf_cache": ["/data/michael/.hf_cache:/hf"]}
  },

  "gpus": {"allowed": [0, 1, 2, 3], "min_free_mib": 23000, "free_polls": 2,
           "max_concurrent": 4},
  "resources": {},

  "families": {
    "default":       {"timeout_min": 60,  "output_gb": 5},
    "train_e5_base": {"timeout_min": 960, "output_gb": 40, "image": "9fc6ed1139f3"},
    "train_e5_large":{"timeout_min": 3420,"output_gb": 120, "image": "9fc6ed1139f3"},
    "train_qwen":    {"timeout_min": 3000,"output_gb": 200, "image": "f4fd45efe541"},
    "encode":        {"timeout_min": 270, "output_gb": 60,  "image": "9fc6ed1139f3"},
    "rank_eval":     {"timeout_min": 60,  "output_gb": 2},
    "beir":          {"timeout_min": 90,  "output_gb": 2},
    "title_lookup":  {"timeout_min": 30,  "output_gb": 1},
    "colbert":       {"timeout_min": 480, "output_gb": 20,  "image": "<colbert id>"},
    "hf_cache":      {"timeout_min": 120, "output_gb": 10},
    "smoke":         {"timeout_min": 60,  "output_gb": 2}
  },
  "default_family": "default",

  "images": {"allow": ["9fc6ed1139f3", "f4fd45efe541", "<colbert id>"],
             "pull": "never"},

  "disk": {"min_free_gb": 50, "headroom": 1.5},

  "env": {"HF_HOME": "/hf", "HUGGINGFACE_HUB_CACHE": "/hf/hub", "HF_HUB_OFFLINE": "1",
          "TOKENIZERS_PARALLELISM": "false", "PYTORCH_CUDA_ALLOC_CONF":
          "expandable_segments:True"},
  "env_whitelist": ["HF_HOME", "HUGGINGFACE_HUB_CACHE", "HF_HUB_OFFLINE",
                    "TOKENIZERS_PARALLELISM", "PYTORCH_CUDA_ALLOC_CONF", "PYTHONPATH"],

  "inputs": ["data/splits/dev_split_fit.jsonl"],
  "outputs": ["/data/DenseAnalysis/outputs/tmp/{job}"],

  "plans": {},

  "rules": {"queue_empty": {"enabled": true, "empty_min": 10},
            "stall": {"enabled": true, "stall_min": 30},
            "container_exited": {"enabled": true}},

  "migration": {"mode": "shadow",
                "status_file": "/data/michael/runlogs/queue_status.tsv",
                "watcher_pid_file": "/data/michael/runlogs/watcher.pid",
                "watcher_script": "queue_behind_e6.sh",
                "heartbeat_file": "/data/michael/runlogs/watcher_heartbeat",
                "drained_file": "/data/michael/runlogs/watcher.drained",
                "cron_contains": "watcher_guard.sh",
                "import_status_file": "/data/michael/runlogs/queue_status.tsv"}
}
```

Rules the loader enforces (each has a refusal test):

- `version` must be 2; a v1 file is refused with the regeneration command.
- `container.prefix` is required, matches `[a-z0-9][a-z0-9_.-]{0,30}[_-]`, and
  container names stay ≤ 63 characters. Legacy patterns need a `(?P<job>…)` group
  and must not repeat the prefix. DenseAnalysis uses `da_`, the same prefix the
  watcher and the live monitor already match, so `legacy_patterns` stays empty and
  queue containers are told apart by their `wakey.*` labels.
- `images.allow` entries must be image IDs (`sha256:…` or a 12+ hex short id).
  Tags, including `latest`, are refused: a tag is a pointer that can move.
- `mounts`: hosts absolute, inside `data_root` but never `data_root` itself;
  targets absolute and not `/`; no two mounts share a target; `workdir` must be
  visible through a mount; `rw_by_family` targets must appear in `ro` and may only
  widen a read-only mount for that family.
- `families`: timeout 1..10,080 minutes, output ≥ 0 GB, optional `image` must be in
  `images.allow`; `checkpoint_at` in (0, 1] (default 0.25); optional `expect_min`
  (0..10,080), `progress_regex` (needs a named `step` group) and `total_steps`;
  `max_concurrent` 1..64 (default 1) caps that family's CPU-only rows;
  `default_family` must name a family.
- `family_match`: a list of `{pattern, family}`; `pattern` must compile and `family`
  must exist. First match wins; no match means `default_family`.
- `gpus.allowed` must be indices the server actually has; `min_free_mib` > 0;
  `free_polls` 1..10; `max_concurrent` 0..64 (0 = one per allowed card).
- `env` keys match the env-name grammar and must all be in `env_whitelist`.
- `plans.<family>` must name a family, carry a 64-hex config sha256, and a total
  of at least one card-hour.
- `migration.mode` ∈ `shadow|smoke|owner`.

`wakey project init` probes owner, data root, GPU ids and images from the server
and writes the file; it requires `--container-prefix` and `--images` (no defaults
are invented). `project validate` runs the same code the daemon runs at startup,
so a bad file fails on the laptop, not at 03:00. `project set container.prefix` is
the only supported rename path.

## 2. Data model

### Job spec (what an agent submits)

```json
{
  "job_id": "dense-20261211-1412-a1b2",
  "project": "dense",
  "name": "grid_1e4_007",
  "family": "train_e5_base",
  "chain": "grid_1e4",
  "deps": [],
  "image": "9fc6ed1139f3",
  "command": ["python", "scripts/run_grid.py", "--name", "grid_1e4_007"],
  "workdir": "/data/DenseAnalysis",
  "gpus": [2],
  "timeout_min": 960,
  "env": {"HF_HOME": "/hf"},
  "inputs": ["data/splits/dev_split_fit.jsonl"],
  "outputs": ["outputs/phase7/quest_both/<tag>"],
  "plan": {"family": "train_e5_base", "config_sha256": "…", "approved_at": "…"},
  "mode": "agent",
  "attempt": 1,
  "resubmitted_from": null,
  "submitted_by": "DESKTOP-KT198MS:session-0d9eea5a",
  "submitted_at": "2026-12-11T05:12:03Z"
}
```

`command` comes from argv after `--` or from `--cmd-file` (JSON list, or one token
per line), the same two paths `remote run` has, so PowerShell argv splitting stops
being a failure mode. `plan` is absent for CPU-only jobs.

### State machine

```
pending ──deps ok──> ready ──preflight ok + slot + plan──> launching ──> running
   │                   │                                        │          │
   │                   └──preflight fail──> blocked <───────────┘          ├─ exit 0 ─> done
   │                                                                        ├─ exit!=0 ─> failed
   └──dep failed──> skipped                                                 ├─ timeout ─> timed_out
                                                                            └─ cancel  ─> cancelled
```

- `blocked` is retryable: preflight re-runs every poll and the reason is recorded
  (`missing input data/splits/dev_split_fit.jsonl`), with one event per transition.
- `launching` is written *before* `docker run` and carries the intended container
  name, so a crash leaves a discoverable record.
- Terminal states are final. A relaunch is a new submission (`attempt+1`,
  `resubmitted_from`).
- `cancel`/`timeout` never signal a process: a `CANCEL` file is dropped into the
  job dir and the daemon stops the container it launched (§12).

### Where state lives (server)

```
<wakey dir>/                        /data/michael/wakeywakey
  audit.log                         600, append-only, every action
  STOP                              global kill switch
  state/
    projects/<project>.json         uploaded, validated config
    queue/<project>/
      jobs/<job_id>.json            spec + status + reason + attempt + container
      chains/<chain>.json           ordered members, state
      queue.log                     append-only transitions
      paused                        dispatch paused, monitor still runs
    jobs/<job_id>/                  per job: meta.json, spec.json, events.jsonl
      CANCEL, STOP                  job-scoped flags
    archive/<yyyy-mm>/<job_id>.json  finished rows, never deleted
```

Per-job JSON with atomic write (`write_json`: tmp + `os.replace`) instead of a
database: the system is one polling loop over a few hundred files.

## 3. Who launches: extend the project monitor into a project daemon

Chosen: **one daemon per project** — `wakey daemon`, the same process as today's
`wakey monitor` (same meta, STOP handling, one-per-project guard) plus a queue
dispatcher. Rejected: a separate runner process, because dispatch and the rules
would then disagree about what is running.

The tick becomes: STOP → `docker ps` → dispatch (preflight, GPU policy, launch) →
rules (stall, queue_empty, container_exited, …). One snapshot, so a job the queue
just launched is visible to the rules in the same poll.

Meta keeps `kind: "daemon"`, `project`, `params`, `pid`, `pid_start`,
`heartbeat_at`. `wakey daemon status` prints queue depth, running jobs, free GPUs
and the lease. Every stream line carries `daemon_heartbeat_age_s`; the laptop
plugin raises `daemon_dead` after three polls above three intervals, because a
dead process cannot report its own death.

### 3a. Shadow logging (phase 3a)

In shadow mode the daemon never launches, so the log must still be pair-able with
what the watcher does later. For every mirrored row it writes **one**
`would_launch` at the row's first eligible scan — the scan where a real row with
that position would have been dispatched — carrying `cards` (the free set at that
scan), `scan` (the tick number) and `reason=shadow`. A separate `cards` line is
written only when the free-card set changes, so the scan-by-scan card state can be
reconstructed without an hourly summary. This is what makes the 3b criteria
checkable: a watcher launch pairs with the shadow row of the same job, on a card
in `cards`, within a bounded number of scans.

The decision order is the watcher's order, not the filesystem's: owned rows are
walked in FIFO submit order, shadow rows by their position in
`migration.plan_file` (stored as `plan_index`, refreshed when the plan is
reordered in place), and every `would_launch` line carries `rank`, the row's
1-based position in that order. A shadow row takes a `max_concurrent` slot exactly
like an owned row, because the owner has the same limit. Ordering by the row
file's `(submitted_at, job_id)` tie-break would give the slots to the
alphabetically first jobs instead of the four the watcher is about to start, and
the 3b pairing would then judge the wrong jobs.

### 3b. Dispatch: `smoke-only` first (phase 3b)

Phase 3b adds a second mode, `--mode smoke-only`, between shadow and live. In it
the daemon launches **only** family `smoke` rows (CPU-only test jobs) and every GPU
row stays a `would_launch` decision with `reason=smoke-only`. Shadow remains the
default: the daemon refuses to start without `--shadow` or an explicit `--mode`,
and `mode=live` is not implemented.

The dispatch path is deliberately narrow, because it is the first code that runs
`docker run` on the shared server:

- **Limits are forced, not configurable.** A smoke container gets
  `--cpus 1 --memory 512m` and `-w /tmp`, whatever `resources` says, and never
  `--gpus` (AGENTS §6.4, §6.5).
- **Refusals are loud and recorded.** `_launch` refuses a row whose family is not
  `smoke`, that reserves GPUs, whose name lacks the `smoke_` prefix (so its
  container cannot start with `da_smoke_`), whose argv carries `--gpus` or a GPU
  environment variable, whose argv lacks the `wakey.owner=<owner>` label, when a
  global `STOP` (in the wakey home), the daemon's `STOP`, or the job's `STOP`
  exists, and when `docker run` itself fails. Each refusal is one
  `launch-refused` line in the queue log plus an audit line; nothing is launched.
- **CPU rows are capped per family.** `families.<name>.max_concurrent`
  (default 1) bounds CPU-only rows of that family; `gpus.max_concurrent` bounds
  GPU rows only. DenseAnalysis sets `smoke.max_concurrent = 1`, `qf`/`both = 4`.
  This is why the smoke phase runs one job at a time without touching the project
  config.
- **Close, then remove.** After the container exits, its exit code and state are
  written to the row first, then the container is removed by name — only when the
  name starts with `<prefix>smoke_` and the `wakey.owner` label matches. A foreign
  label is a `remove-refused`; there is no `docker rm -f`, no prune.
- **Mounts are per directory, per family.** `mounts.rw_by_family` lets `qf`/`both`
  write `/data/DenseAnalysis` while `smoke` sees it read-only; dense's `smoke`
  family has no rw mount at all. Validation rejects two entries with the same
  container target, which is how the v3 config's `/data/DenseAnalysis` rw+ro
  collision was caught before a launch.

Phase 3b still does not install a plan, does not touch the watcher's cron line and
does not dispatch GPU work; the GPU path (`_launch` for approved plans) stays in
phase 3c behind the user's plan approval.

## 4. GPU policy on a shared server

For every `ready` GPU job, in order:

1. **Plan.** `plan_check(config, command, gpus, family)` must pass — same family,
   same config hash (sha256 over family, image, command, env, mounts, gpus), a
   recorded approval. Otherwise `submit` refuses with exit 3 and names the reason.
2. **Allow-list / requested set.** An explicit GPU list must be inside
   `gpus.allowed`; a card outside it is refused (`blocked`, the reason names the
   card), never silently moved. No `--gpus all`, ever.
3. **Free.** A card is free only if there is no compute process on it (anyone's)
   and `memory.used` leaves at least `min_free_mib`, on two consecutive polls
   (`free_polls`). Foreign processes count; an idle-looking card is never assumed
   ours. Measured peaks for dense: e5-base 21.0 GB, Qwen LoRA 22.5 GB, e5-large
   16.3 GB — hence 23,000 MiB.
4. **Whole set at once.** A 4-GPU job (`device=0,1,2,3`) needs all four free
   simultaneously; the reservation is written to state before the next job is
   considered in the same tick, so two jobs cannot claim the same card.
5. **Never preempt.** No stop, no signal, no eviction, no fallback card. The job
   stays `ready` with `blocked_reason: gpu_busy` and its wait time is reported.
6. **Concurrency.** `gpus.max_concurrent` (dense: 4) caps running **GPU** jobs per
   project; a CPU-only row is capped by `families.<family>.max_concurrent`
   (default 1, so smoke runs one at a time and qf/both set 4). The global test-job
   cap (4 concurrent, CPU-only, < 3 min) is unchanged and enforced by the guard.
7. **Timeout.** `families.<family>.timeout_min` (2× the measured wall time) stops
   the container the daemon launched, after the label + prefix + `wakey.job` check,
   and records `timed_out`.
8. **Contention re-check.** After a launch the daemon re-checks the card on the
   next poll; a foreign process that appeared produces one `gpu_contended` event
   (report-only).

Exact argv the daemon runs (`subprocess.run(list)`, no shell):

```
docker run -d \
  --name <prefix>grid_1e4_007 \
  --label wakey.owner=michael \
  --label wakey.project=dense \
  --label wakey.job=grid_1e4_007 \
  --gpus '"device=2"' \
  --pull=never \
  -v /data/michael/DenseAnalysis:/data/DenseAnalysis:ro \
  -v /data/michael/logicol:/data/logicol:ro \
  -v /data/michael/.hf_cache:/hf:ro \
  -v /data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs:rw \
  -w /data/DenseAnalysis \
  -e HF_HOME=/hf -e HUGGINGFACE_HUB_CACHE=/hf/hub -e HF_HUB_OFFLINE=1 \
  9fc6ed1139f3 \
  python scripts/run_grid.py --name grid_1e4_007
```

- `--gpus` carries the inner double quotes because docker parses a CSV device
  request and `subprocess` has no shell to strip them; multi-card is
  `'"device=0,1,2,3"'`.
- Labels are checked again at every stop/remove, so a container of ours with a
  wrong label is refused rather than trusted.
- No `--cpus`/`--memory` for dense until measured (§0.7). No `--rm`: the daemon
  stores exit code, wall time, log tail and `runlogs/jobs/<job>.log` before
  removing the container.
- Mounts are exactly the declared ones; `--pull=never` for real jobs too.

## 5. Preflight before launch

Runs on every `ready` job, on the server, before any docker call, and is read-only.
A failure moves the job to `blocked` with one report-only event.

- **Inputs.** Every `inputs` glob must expand to ≥ 1 file and every literal path
  must exist, on the *host* path the container will see through the mounts. A path
  no mount covers fails before any shell call (the `grid_1e4_007` case: `dev.jsonl`
  did not exist and the job died 7 h in).
- **Dev split is a file now.** The 139 dev queries are built in code
  (`p179::split_fit`). Materialise them once as
  `data/splits/dev_split_fit.jsonl` with a sha256 in its sidecar, make `p179` and
  `p312` read that file and fail when it is absent, and then preflight can check
  it. Without this the queue cannot tell a good job from the one that killed the
  grid.
- **Outputs.** The parent of each output must be writable or creatable; a declared
  output that already exists is refused (no silent overwrite of a finished arm).
  Shared aggregate files (`evidenced/*_eval.json` tables) are either moved to
  per-job files with a separate table step, or declared `append` outputs that are
  never refused (§15).
- **Sidecars.** Every `.npy` input needs its `.json` sidecar. Files that predate
  the rule are backfilled once, with a recorded decision — no exemption list.
- **Disk.** Free space on the host path of `workdir` must cover
  `disk.min_free_gb` (50) plus `disk.headroom` (1.5) × the family's `output_gb`;
  the check prints the arithmetic (`need 57.5 GB = 50 GB floor + 1.5x 5 GB`).
- **Image.** `docker image inspect` succeeds for the family's image and it is in
  `images.allow`; `pull` is `never`.
- **Command.** `bash -n` for shell entry points, `python3 -c compile(...)` for
  Python (compiling writes no `__pycache__`). A command with no `.py`/`.sh` token
  is accepted but marked `unchecked_command: true`.
- **Env.** Every key must be in `env_whitelist`; values come from the project file
  on the server, never from the laptop environment, and are never printed.

## 6. Job families for DenseAnalysis

Paths are relative to `/data/DenseAnalysis` unless marked. Every exact path and
glob is `[verify]`; the structure is a fact.

Operationally the project now runs two families plus smoke, because the timeout and
the checkpoint fraction follow the arm, not the script:

| family | covers | `timeout_min` | `checkpoint_at` | `expect_min` | `max_concurrent` |
|---|---|---|---|---|---|
| `qf` | every job except the patterns below (qf arms, encoders) | 120 | 0.25 (no wake in practice: jobs finish under 30 min) | 6 (measured 4–6 min) | 4 |
| `both` | `e_both_*` (1,500 steps, full corpus) | 3300 | 0.10 | 1633 (measured 97,982 s) | 4 |
| `es750` | `es750_*` (750 steps; a `total_steps` header in the log wins) | 1320 | 0.10 | 660 | 4 |
| `wa_e5b` | `wa_e5b_*` (encode + rank + BEIR, no training) | 540 | 0 (off) | 270 | 4 |
| `beir_logicol` | `beir_logicol_*` (encode + BEIR) | 120 | 0 (off) | 60 | 4 |
| `smoke` | `smoke_*` | 10 | 0.25 | — | 1 |

`checkpoint_at: 0` means **checkpoint off**: a family whose log has no `step … loss …`
lines (encode, rank, BEIR passes) prints no percent, so there is no point to wake at and
`container_exited` already covers the end. The daemon skips the checkpoint for such a
family; the validator accepts `0` or `(0, 1]` and refuses anything else.

Family `smoke` is launched with `--cpus 1 --memory 512m -w /tmp` whatever the project
`resources` say (AGENTS 6.4, phase-3b design): the preflight dry run prints that same
argv, so the command a user approves is the command docker receives.

`max_concurrent` is the cap for CPU-only rows of that family; GPU rows are capped by
`gpus.max_concurrent`. `smoke = 1` is what makes the phase-3b smoke run serial
without editing the project config.

`family_match` maps a name the watcher launched to a family
(`[{"pattern": "^e_both_", "family": "both"}]`); everything else falls back to
`default_family` (`qf`). The table below is the map of what each script needs, which
does not change.

| family | script | inputs (must exist before launch) | outputs | timeout |
|---|---|---|---|---|
| train_e5_base | p179 | QUEST train rows; corpus text; `band_frozen_e5init.npy`; e5-base-v2 snapshot rev `f52bf8ec` in the HF cache; qf also the 768-d frozen corpus matrix | `outputs/phase7/quest_both/<tag>/` + `<tag>.json` | 960 min (measured 7.7 h) |
| train_e5_large | p179 + GradCache | as above, rev `f169b11e`; qf also `outputs/phase6/enc_probe/e5-large-v2/corpus.npy` (1024-d) | as above | 3420 min (measured 28 h) |
| train_qwen | p179 `--lora` | as above, rev `97b0c614`; qf also `…/qwen3-embedding-0.6b/corpus.npy` | as above, plus a merged checkpoint | 3000 min (14 h grid / 50 h 1,500 steps) |
| encode | p313 | trained doc tower (merged if LoRA); corpus text | `quest_both/quest_<tag>.npy` + sidecar, chunk dir | 270 min (1.5 h e5-large, 4.3 h Qwen) |
| rank_eval | p226 / p312 | corpus matrix **with sidecar**; query tower; QUEST `test.jsonl` (1,727 queries) or the dev split | `evidenced/ranked_quest_<tag>.npz`, `evidenced/<tag>_eval.json` | 60 min |
| beir | p301 | six BEIR collections `[verify path]`; towers | `evidenced/beir_*.json` | 90 min |
| title_lookup | p300 | 2,000-document sample (seed 0); towers | `evidenced/title_lookup_*.json` | 30 min |
| colbert | p308 / p311 | corpus text; `colbert-ir/colbertv2.0` snapshot | `evidenced/ranked_quest_colbert_zs.npz`, `colbert_zs.json`, index dir | 480 min |
| hf_cache | — | offline cache miss for a pinned revision | `.hf_cache` (rw mount) | 120 min |
| smoke | any | same inputs as the family it smokes | `outputs/smoke/<job>/` only | 60 min |

Images — pinned by ID, never by tag:

| image | ID | used by | notes |
|---|---|---|---|
| `logicol-repro:v1` | `9fc6ed1139f3` | e5-base/large, Contriever, LogiCoL, BEIR, title | torch 2.3.0, transformers 4.40.1, tokenizers 0.19.1, CUDA 12.1; cannot load the Qwen3 tokenizer |
| `mci-family:latest` | `f4fd45efe541` | Qwen3 zero-shot and training | transformers 4.57.6, tokenizers 0.22.2 |
| `colbert-quest:v6` | `[verify]` | ColBERT zero-shot | v5 stack + CUDA 12.4 toolkit |

Superseded and never allowed: `colbert-quest:v1`–`v5`.

## 7. Wake policy

| event | `--mode agent` (default) | `--mode chain` (`--after A`) |
|---|---|---|
| job `done` | one wake, digest | silent (recorded) |
| `failed` / `timed_out` / `cancelled` | one wake, digest | one wake; remaining members become `skipped` |
| `unknown` (row only: container gone, no exit code anywhere) | no extra wake; the row is terminal but never a failure | same |
| `preflight_failed` | one wake, report-only, no playbook | same |
| chain finished | — | one wake with the member table |
| `queue_empty`, `stall`, `disk_low`, `oom_killed`, `restarting`, `daemon_dead` | unchanged rules | unchanged rules |
| `checkpoint` (one per job) | one wake at 25 % of the expected wall time | same |
| playbook `fix_and_rerun` | applies as today (import_error, missing_file, hf_offline_cache_miss; ≤ 2 attempts per job+label, ≤ 2 automatic reruns across labels) | same |

### 7a. Mid-job checkpoint

One wake per job, once, at `families.<family>.checkpoint_at` of the way in (default
0.25, `both` 0.10) — early enough to stop a job that is going nowhere, late enough
that the log says something real.

`checkpoint_at: 0` disables the checkpoint for that family. `wa_e5b` and
`beir_logicol` use it: encode, rank and BEIR passes print no `step … loss …` lines, so
the percent would come only from the clock and the wake would duplicate
`container_exited`.

- Progress comes from standard `WAKEY step=N total=T loss=X` lines when present:
  they alone own `step`, `total` and all loss statistics (first, current, min,
  trend). The family's `progress_regex`, with named groups `step` (required),
  `loss`, `step_s`, `peak`, `elapsed`, `total`, then only fills auxiliary fields
  WAKEY lacks for the same step, such as `step_s`, `peak` and `elapsed`; this
  prevents the trainer's averaged loss and WAKEY's exact loss from mixing.
  Without WAKEY lines the custom regex remains authoritative as before. The source is the first
  that answers, in this order: each queue watcher's `job_log_glob`
  (`runlogs/jobs/<job>.log`), then the container's own stdout read with
  `docker logs --since <last read>` (v8). The second path exists because a job can
  be started outside the watcher with its output only in the container log
  (`es750c`, 2026-12-14). `total_steps` in the family config, a `stop_at` printed in
  the log header, or a `total` group in a step line sets the denominator; order is
  step line, header `stop_at`, configured `total_steps`, header `steps` (the header
  prints the *schedule* length, which can exceed the steps the job runs). Without any
  of them the elapsed time against `expect_min` is used and the digest says
  `[from expect_min]`.
- `expect_min` comes from the submit (`--expect-min`) or, for a job the watcher
  launched, from the family's `expect_min`. A job with no expectation at all gets no
  checkpoint, because "a quarter of the way in" has no denominator.
- A job discovered on the server (adopted row) has no submit record, so its family
  comes from `family_match` in the project config, first matching pattern wins; a
  name that matches nothing falls back to `default_family` and is logged once as
  `family-default`.
- The digest carries percent, step/total, loss first/current/min and the trend over
  the last ten points, step time, ETA and peak memory, plus the submit-time
  `--expect` text.
- A nan/inf loss fires immediately as `nan_loss`, whatever the percent.
- Only jobs with `expect_min > 30`, never `smoke_*`; the shadow daemon only writes
  `would_checkpoint` (job, reason, percent, percent source, ETA) to `queue.log`.
- Fire state is one entry per job in the project episodes file
  (`state/daemons/<project>.episodes.json`, rule `checkpointed_jobs`), so a restart
  -- with a new daemon id, another job dir -- does not repeat a checkpoint (v8).

### 7b. Several queue watchers, and exits docker already forgot

A project may run more than one queue watcher (DenseAnalysis: `main` plus `es750c`
since 2026-12-14). `migration.watchers` is a list; the older flat keys
(`status_file`, `job_log_glob`, `watcher_pid_file`, ...) describe `watchers[0]`, so
a config without the list behaves exactly as before.

- `watcher_dead` runs once per watcher, with its own episode keyed by watcher name,
  its own pid/heartbeat files, its own drained marker and its own queue log. One
  watcher dying does not silence the other.
- Status tables (`status_file`) and job log globs are tried for every watcher in
  config order; the first row found for a job name wins.
- Exit code for a container that `--rm` already removed comes from
  `docker events --since <last tick> --until <now> --filter event=die`, filtered to
  this project's container prefix. `_close_finished` order is: the
  `container_exited` event, then the die event, then the status table, then
  `unknown`. The row stores which source it used.

- Coalescing stays: events within `coalesceSeconds` become one message, one block
  per event, digest first.
- Episode state survives an engine restart. `queue_empty`, `stall`, `early_error` and
  `watcher_dead` record their current episode (start time, container id) and whether
  they already fired in `state/daemons/<project>.episodes.json`; a restarted daemon or
  monitor loads it, so a restart does not re-announce an empty queue, a stall or a dead
  watcher the previous engine already reported. An episode ends only on a real
  transition: a matching container appears, a new log line arrives, the container id
  changes, or the watcher is alive again.
- Caps: `wake.cap_per_hour` per loop key (queue job: its `chain`; agent mode:
  `job_id`; monitor events: `job:rule:container`), plus the per-session cap. Cap
  notes are delivered once per key.
- A chain wake is keyed by the chain, so 12 arms finishing do not produce 12
  wakes.
- A playbook rerun goes through `wakey submit --after` with the same `chain`,
  `attempt+1`, `resubmitted_from`; `max_total_attempts_per_job` counts both.
- `smoke_*` jobs are always report-only.

### 7c. A restart must not lose an exit

The docker-events cursor, the last-seen container set and the exits already reported are
project state (`state/daemons/<project>.episodes.json`, group `containers`), not daemon state. On
start the daemon reconciles the gap: `docker events --since <previous last_tick>` first (source
`docker events`, so a `--rm` container's exit code survives), the status tables second (source
`status_file`). Dedupe is by job plus container id, or the row's end time when the container is
gone, so a second start cannot resend an exit that was already delivered; an exit that happened
while no engine ran is still a normal `container_exited` event and a wake. `wakey_note` accepts a
job that has a queue row on the lab even without a wake of its own, and still rejects an unknown
one.

## 8. Laptop-local jobs

Same interface, one flag: `--local`, running through `supervisor.start_job`
(hidden console, stall/timeout rules, digest, events); `status`/`cancel` read the
same queue files under the laptop state dir.

- A local job dies with the app (Windows job object): the wake is `lost`, not
  `failed` — the same behaviour as `wakey run`, stated rather than papered over.
- No GPU policy: `status --local` prints `local: gpu policy not applied`.
- Chains and terminal-on-failure rules are identical.

## 9. Watcher behaviour the queue must keep

1. **Chains per arm.** train → encode → rank/eval; the next stage starts only when
   the previous is `done` and its artefact has a sidecar. Use `--after`; never
   infer completion from a file's existence alone.
2. **Whole-set reservation.** 4-GPU DDP jobs need all four cards free at once.
3. **No double booking within a tick.** A device table plus the `prev` poll, and
   the reservation is written to state before the next job is considered.
4. **Reap before remove.** Exit code, wall time, log tail and status row first, then
   remove the labelled container. No `--rm`.
5. **Terminal states are final.** A failed row is never relaunched automatically.
6. **Adopt, do not relaunch.** At import/cutover, a running `<prefix>*` container is
   adopted as `running` (as D-238 did); `queue import` creates specs only for rows
   that never started and checks `docker ps` for live names first.
7. **The cron guard must go at cutover.** `watcher_guard.sh` runs every 10 minutes
   and would restart the old watcher, creating two owners. The checklist prints
   the cron line; the user disables it; the daemon refuses ownership while the line
   is still there (§12).
8. **Kill-first restart = one-per-project guard.** `ps -p PID -o args=` with a
   bracket pattern plus `kill -0`, never `pgrep -f`.
9. **Drained is not dead.** Keep the D-232 behaviour in `daemon status`.

## 10. Migration for DenseAnalysis

The project watcher stays the owner until the queue passes a smoke-only trial.
Four reversible phases:

0. **Shadow.** `migration.mode: "shadow"`: the daemon runs the queue in dry-run
   against the real `queue_status.tsv`, writing `would_launch` lines to
   `queue.log`; it launches nothing. Compare one day of decisions with the
   watcher's log; every disagreement is a queue or config bug.
1. **Smoke-only.** `mode: "smoke"`: only `smoke_*` jobs launch, CPU-only, chained
   with `--after`. Three consecutive green smokes with the real launcher.
2. **Cutover.** `mode: "owner"`: the daemon dispatches, the watcher is stopped by
   pid (alive, `ps -o args` matches `queue_behind_e6.sh`, §6.3), the pid file moves
   to `.trash/`, and the user disables the cron line. The daemon refuses to
   dispatch while a live foreign watcher owns the queue, and refuses ownership
   while the cron line is present (`crontab -l`, read-only).
3. **Import, not sync.** `wakey queue import --status-file` reads
   `queue_status.tsv` once, creates specs for rows that never started, adopts
   running containers; afterwards the file is read-only history.

Rollback is one command: `wakey queue pause` (dispatch stops, monitor keeps
running), then restart the watcher by its own script. Nothing in the queue deletes
a run or a log; `archive/` only moves rows.

## 11. Root-owned outputs and the HF cache

- Job containers run as root, so outputs are root-owned and `michael` cannot move
  them to `.trash`. `.trash` moves of job outputs therefore run through a labelled
  helper container (`docker run --rm` of the project image, labels
  `wakey.owner/project/role=trash`): it may `mv` only a path inside the project's
  **rw mounts** — never a read-only mount, never a mount root, never the wakey dir
  or anything containing it — into `<project root>/.trash/<timestamp>/`, and every
  other destination is refused. `--user $(id -u):$(id -g)` is added per image only
  after the DenseAnalysis agent verifies the image tolerates it.
- The HF cache is mounted read-only for jobs. Populating it (the
  `hf_offline_cache_miss` playbook) is its own job with the cache mounted
  read-write (`rw_by_family`) and the same guard checks.

## 12. New power vs AGENTS.md §6 (the diff — shown, not applied)

Each line is a capability the queue adds and the rule text that must change with
it. **Nothing here is applied**; the user approves this diff together with phase 2.

**§6.1 Where wakey may write** — new sentence:

> A queue container writes only to the rw mounts declared in the project config;
> the wakey dir is never mounted.

**§6.2 Deleting on the server** — new sentence:

> Queue rows and job dirs are never deleted; finished rows move to
> `state/archive/<yyyy-mm>/`. `.trash` moves of root-owned job outputs run through
> a labelled helper container, because the host user cannot move them. The helper
> may `mv` only a path inside the project's rw mounts (never a mount root, never
> the wakey dir) into `<project root>/.trash/<timestamp>/`, and nothing else; a
> destination outside `.trash` is refused.

**§6.3 Processes** — new sentence:

> The queue signals nothing. Cancel and timeout are file flags (`CANCEL`, `STOP`)
> read by the daemon, which then stops only containers it launched, after checking
> the configured container prefix, the label `wakey.owner=michael` and the label
> `wakey.job=<job_id>`. Its log tail and exit code are stored first.

**§6.4 Docker** — the test-only limits become explicitly test-only:

> Test containers keep `--cpus 1 --memory 512m`, no `--gpus`, `--pull=never`. Real
> jobs launched by a project daemon are named `<project prefix><job>`, carry the
> labels `wakey.owner`, `wakey.project`, `wakey.job`, use `--gpus
> '"device=…"'` for the cards the daemon decided are free, `--cpus/--memory/
> --shm-size` only from the project config, `--pull=never`, no `--rm`, and exactly
> the declared mounts. A mount whose host contains the wakey dir is refused.

**§6.5 GPUs and load** — new paragraph:

> `gpus.allowed` names the cards this project may use (`[0, 1, 2, 3]` for dense); a
> card is free only when it has no compute processes (anyone's) and at least
> `min_free_mib` free on two consecutive polls. Foreign processes make a card not
> free and are never touched. A multi-card job reserves the whole set. The queue
> never preempts, never falls back to another card, and never runs more than
> `gpus.max_concurrent` jobs. After a launch the daemon re-checks the card and
> reports `gpu_contended` once; it does not stop or move the job. GPU jobs need an
> approved plan (family + config hash + seeds + card-hours), recorded in the
> project file; a submit without one is refused.

**§6.6 Enforcement and audit** — new paragraph:

> The daemon enforces §6.1–§6.5 itself, with a refusal test for each: a mount
> outside `data_root` or exposing the wakey dir, a GPU outside the allow-list, an
> image not on the server, a stop of a container whose labels do not match, a
> dispatch while a foreign watcher or the cron guard owns the queue, a GPU submit
> without an approved plan. Every launch appends one audit line (time, session,
> `action=launch`, job, container, image ID, GPU ids, command hash); cancel,
> timeout, stop and archive append their own.

**New §6.7 Queue ownership:**

> Only one owner may dispatch for a project. The queue refuses to launch while
> `migration.watcher_pid_file` names a live watcher whose args match, and while
> `migration.cron_contains` appears in `crontab -l`. A second daemon is refused by
> the existing one-per-project guard. Cutover is recorded in `audit.log`
> (`action=queue-owner`).

No rule is weakened; two are narrowed to "test containers only", and three
sections/paragraphs are added.

**§9/§10 (approval)** — replaces "ask before any GPU job":

> GPU approval is per plan: family, config hash, seeds and card-hour estimate,
> approved by the user in conversation (time and text recorded). Members of an
> approved plan may be submitted without further approval, within
> `gpus.max_concurrent`, the timeouts and the free-card rule. A new family or a
> changed configuration needs a new approval. CPU-only smoke needs none.
>
> Agents never run `wakey project approve`; only the user does. The command
> requires `--approval-text` with the user's exact words, records the session that
> ran it (`DSH_SESSION_ID`, else `terminal`) in the plan and in the audit log, and
> `wakey doctor` warns when a plan was approved from an agent session.

## 13. CLI signatures

Implemented in phase 1 (✅) and designed for later phases:

```
✅ wakey project init --container-prefix PREFIX --images ID[,ID]
                      [--project NAME] [--repo PATH] [--remote HOST]
                      [--data-root DIR] [--workdir DIR] [--target T]
                      [--gpus 0,1,2,3] [--min-free-mib 23000] [--max-concurrent 4]
                      [--family NAME:TIMEOUT_MIN:OUTPUT_GB ...] [--default-family NAME]
                      [--mount-ro HOST[:TARGET] ...] [--mount-rw HOST[:TARGET] ...]
                      [--mount-rw-family FAMILY:HOST[:TARGET] ...]
                      [--disk-headroom 1.5] [--legacy-pattern REGEX]
                      [--env KEY=VALUE ...] [--env-whitelist KEY ...]
                      [--cpus N] [--memory 48g] [--shm 16g] [--force]
✅ wakey project show|validate [FILE] [--json]
✅ wakey project set container.prefix PREFIX [--file FILE]
✅ wakey project approve --family F --cmd-file FILE --approval-text "the user's exact words"
                         [--gpus 0,1] --card-hours N [--seeds 0,1,2]
                         [--approved-by NAME] [--at ISO] [--file FILE]
   (the approval text is required; the session that ran it is recorded in the plan
    and the audit log, and doctor warns when it was an agent session)

✅ wakey submit [--dry-run] [--project-file FILE] [--remote HOST]
               (--cmd-file FILE | -- CMD [ARG...])
               [--name NAME] [--family F] [--gpus 0,1 | --cpu-only]
               [--chain CHAIN] [--after JOB_ID ...] [--mode agent|chain]
               [--input GLOB ...] [--output PATH ...] [--json]
   (a GPU submit without an approved plan exits 3; with --remote the spec is
    uploaded to the server queue; without a dispatcher nothing launches)

✅ wakey status [--project NAME] [--chain CHAIN] [JOB_ID] [--json]
✅ wakey cancel [--project NAME] JOB_ID [--reason TEXT] [--json]
✅ wakey queue add --file PATH [--json]              # server, internal
✅ wakey queue list [--project NAME] [--json]
✅ wakey queue pause|resume [--reason TEXT]
✅ wakey remote status|cancel HOST, wakey remote queue list|pause|resume HOST
   wakey daemon run --project NAME [--poll 30] [--dry-run]     # phase 3, server
   wakey daemon status [--project NAME] [--remote HOST]
```

Phase 2 writes rows (`pending`, `ready`, `blocked`, then `cancelled` on cancel) and
never dispatches: there is no daemon yet, so no job is launched.

Exit codes: 0 ok / 1 failure / 2 usage / 3 refused. `submit --dry-run` prints the
family, the plan check, the full docker argv and the preflight result without
uploading or launching anything — the §6.6 "show the exact command first" path.

## 14. MCP tool signatures

New tools on the existing stdio server (`wakey mcp`, local or `--remote`). All three
are implemented in phase 2; the remote form uses the ssh seams of the feed.

```json
{"name": "wakey_submit",
 "description": "Submit a job to the project queue. Returns the job id. Blocks nothing; use wait_for_event for the wake.",
 "inputSchema": {"type": "object", "required": ["cmd_file"],
   "properties": {"cmd_file": {"type": "string"},
                  "name": {"type": "string"},
                  "family": {"type": "string"},
                  "chain": {"type": "string"},
                  "after": {"type": "array", "items": {"type": "string"}},
                  "gpus": {"type": "array", "items": {"type": "integer"}},
                  "env": {"type": "object"},
                  "mode": {"type": "string", "enum": ["agent", "chain"]},
                  "dry_run": {"type": "boolean", "default": true}}}}
```

```json
{"name": "wakey_status",
 "description": "Queue and job status for one project: ready/blocked/running rows, GPU state, plan, chain progress.",
 "inputSchema": {"type": "object", "properties": {
   "job_id": {"type": "string"}, "chain": {"type": "string"},
   "json": {"type": "boolean", "default": true}}}}
```

```json
{"name": "wakey_cancel",
 "description": "Cancel a job: sets a CANCEL flag; the daemon stops its container. Does not kill processes.",
 "inputSchema": {"type": "object", "required": ["job_id"],
   "properties": {"job_id": {"type": "string"}, "reason": {"type": "string"}}}}
```

`plan` is a required argument of `wakey_submit` for any job with `gpus`; the tool
refuses and names the missing or mismatched plan. `wait_for_event`, `list_jobs`
and `job_digest` keep their signatures; queue jobs appear in `list_jobs` with
`state` and in `job_digest` with today's digest shape, so the agent loop does not
change: `submit → end turn → [wakey] digest → status → submit next / fix / stop`.

## 15. Status, and what only the DenseAnalysis agent can answer

Implemented (phase 1):

- `src/wakey/project.py` — schema v2, container prefix/legacy patterns, mounts
  (ro/rw/rw_by_family), gpus, families, images, disk, env, plans, migration,
  `docker_argv`, `host_path`, `set_container_prefix`, `approve_plan`, `plan_check`.
- `src/wakey/preflight.py` — read-only checks (inputs, sidecars, outputs, disk with
  the per-family threshold, image, command syntax, env) and the free-card decision.
- `src/wakey/project_probe.py` — read-only server probe for `project init`.
- CLI `project init|show|validate|set|approve` and `submit --dry-run` with the plan
  gate; `project approve` requires the user's exact words and records the session.
- `src/wakey/trash.py` — the `.trash` helper container: refusals for a path outside
  the rw mounts, a mount root, the wakey dir, a bad timestamp, and a destination
  outside `<project root>/.trash/<ts>/`.
- `wakey doctor` — a `plans` row that warns when a plan approval came from an agent
  session (`DSH_SESSION_ID` set) instead of a terminal.
- Tests: `tests/test_project.py` (59), `tests/test_preflight.py` (20),
  `tests/test_trash.py` (7); full suite 327 collected, 1 skipped on 3.12 and 3.10.

Implemented (phase 2):

- `src/wakey/queue.py` — server-side state under `<wakey home>/queue/<project>/`:
  `jobs/`, `chains/`, `incoming/`, `queue.log`, `paused`, `archive/<yyyy-mm>/`;
  atomic JSON writes, mode 600, an audit line per action. Rows go to `pending`,
  `ready` or `blocked` (with the preflight result and the blocked reasons);
  `cancel` writes a `CANCEL` flag and moves a not-yet-launched row to `cancelled`;
  `pause`/`resume` write a flag file (nothing is deleted).
- `wakey submit` without `--dry-run` uploads the spec to `incoming/` and calls
  `queue add`; with `--remote` the upload and add run on the lab. No dispatcher
  exists, so nothing is launched.
- `wakey status`, `wakey cancel`, `wakey queue list|pause|resume`, and the remote
  passthroughs `wakey remote status|cancel HOST` and
  `wakey remote queue list|pause|resume HOST`.
- MCP tools `wakey_submit` (dry-run by default), `wakey_status`, `wakey_cancel`.
- Tests: `tests/test_queue.py` (12), `tests/test_queue_cli.py` (10); full suite 350
  collected, 1 skipped on 3.12 and 3.10, node 57.

Not implemented: dispatch/daemon, timeouts and reaping by a daemon, `import`/cutover,
`daemon_dead`, `gpu_contended`, digest for queue rows. Phase 1–2 only read the lab;
the AGENTS.md §6 diff in §12 is **applied** (user approval, phase 2 start).

Implemented (phase 3a — shadow daemon only):

- `wakey daemon run --project P --shadow` replaces the project monitor: one process
  per project, same rules, same event stream, plus dispatch decisions. `--shadow` is
  the only accepted mode; without it the CLI exits 3.
- **One rules engine per project.** A daemon refuses to start while a monitor of the
  same project is alive (pid + start check) and a monitor refuses while the daemon
  runs; both exit 3 with the running id. The order is stop → `status=stopped` → start,
  so the event stream never has two rules engines or a coverage gap.
- **Rules come from the project file only.** `project.monitor_rules()` builds the
  monitor/daemon rule config from `container` (match pattern), `monitor` (poll,
  exclusions, per-rule cap), `migration` (status table, job-log glob, watcher pid /
  heartbeat / drained / queue-log paths, watcher process pattern) and `rules` (rule
  parameters). The daemon refuses `--rules`: a hand-kept copy drifted from the
  config once already (the live 10:57 file was 1553 bytes while the local copy was
  1177 and neither carried the new keys inside the rule), so there is deliberately
  no second source. `container_to_job` is `strip prefix: <container.prefix>`.
- **First-tick reconcile.** Before its first decision the daemon reads the last
  `heartbeat_at` of any earlier monitor or daemon for the project, then reports one
  `container_exited` (source: the status file) for every status row that ended after
  it, and none for rows before it. A restart cannot re-report the same exit.
- Tick order: STOP → `docker ps` (pattern from `container.prefix` + legacy patterns)
  → `nvidia-smi` → decision → rules (stall, queue_empty, container_exited, …) →
  shadow input. The `docker ps` result is the same snapshot the rules use.
- Decision per non-terminal row: `shadow` rows wait (`shadow`), deps (`deps`),
  `pending` (`deps`), `blocked` (`preflight`), no approved plan (`plan`),
  `max_concurrent`, GPU not free on `free_polls` consecutive polls (`gpu_busy`), else
  `launch`. A multi-card job books its whole set, and two ready rows in one tick
  cannot claim the same card. A decision is written to `queue.log` only when it
  changes for that job (`would_launch job=… gpus=… reason=…` /
  `would_wait job=… reason=…`), plus one `summary` line per hour (`rows`,
  `shadow_rows`, `active`, `free`, `changed`); an unchanged tick writes nothing.
- Shadow input (read-only): only the jobs the watcher still has pending in
  `migration.plan_file`, as rows with `shadow: true` that are counted and reported
  but never dispatchable. A `queue_status.tsv` row outside the current plan is not
  mirrored (the first version mirrored all 133 historical non-terminal rows and
  produced ~190k log lines a day). A mirrored job that leaves the plan moves to
  `queue/archive/<yyyy-mm>/rows/` (`shadow-prune`), never deleted. Running containers
  that match the prefix are adopted as `running` rows (not dispatch candidates).
- `queue.log` is append-only and rotates at 20 MB into
  `queue/archive/<yyyy-mm>/queue-<stamp>.log`; nothing is truncated.
- `_launch` raises instead of running: phase 3b is a deliberate code change, not a
  flag. Nothing is launched, stopped or signalled; nothing is written outside the
  wakey dir.
- Heartbeat: each tick writes `<home>/daemons/<project>.json` (pid, pid_start,
  started_at, last_tick_at, poll_s, mode, shadow, target, ticks). Every stream
  keepalive carries those rows; the laptop plugin wakes `daemon_dead` once per daemon
  incarnation when `age_s > 3 × poll_s`, re-arms when it ticks again.
- `wakey daemon status [--project P]`, `wakey remote daemon HOST --project P
  --shadow [--dry-run]`, `wakey remote daemon HOST --status` (no `--project`: the only
  configured project, error when several), and `wakey remote daemon HOST --stop ID`
  (job-scoped `STOP` file, no signal).
- Tests: `tests/test_daemon.py` (33), `tests/test_project.py` monitor-rules
  derivation, `tests/test_queue.py` rotation, node keepalive/`daemon_dead` tests; full
  suite green on 3.12 and 3.10.

Not implemented (phase 3b): launching, timeouts, reaping, `gpu_contended`, digest for
queue rows, `import`/cutover, the watcher-ownership refusal (`crontab -l` check).


Open items for the user, and for the DenseAnalysis agent (`[verify]` above):

1. The pinned ID of `colbert-quest:v6` (the DenseAnalysis agent's `[verify]`
   report), and the remaining `[verify]` paths below. The container prefix is
   decided: `da_` — queue containers are told apart by the `wakey.*` labels, and
   the live monitor's `^da_` pattern keeps matching during the changeover.
2. Exact input/output paths per family, the BEIR collection path, and which
   scripts write shared aggregate outputs (per-job files or `append`?).
3. Which `.npy` inputs lack sidecars, and whether any script hard-codes `/hf`
   instead of reading `HF_HOME` (the mount plan assumes `HF_HOME=/hf`).
4. Whether each image runs as root and would work with `--user michael's
   uid:gid`; host RAM and the peak RSS of the ColBERT k-means and e5-large
   GradCache runs, before any `resources` cap is set.
5. Does AGENTS.md get the §12 diff (including plan-level GPU approval) now, or
   with phase 2? — Answered: applied to the repository AGENTS.md at phase 2 start.
   The §9/§10 approval paragraph is applied by the DenseAnalysis side to the global
   file at cutover; agents still never run `wakey project approve`.

Prompt for the DenseAnalysis agent to fill the `[verify]` items:

```
Read-only, no launches. For the WakeyWakey queue config, report from the scripts
(file:line), not from memory:
1. Per job family (train e5-base/e5-large/Qwen3, encode p313, rank/eval p226/p312,
   BEIR p301, title p300, ColBERT p308/p311): every input path or glob it opens,
   every output path it writes, and whether any output is a shared file updated by
   several jobs.
2. Which .npy inputs lack a .json sidecar.
3. Whether any script hard-codes /hf (vs reading HF_HOME).
4. Image IDs for logicol-repro:v1, mci-family:latest, colbert-quest:v6.
5. Host RAM, and the peak RSS of the ColBERT k-means and the e5-large GradCache
   runs if recorded.
6. Whether each image runs as root and would work with --user michael's uid:gid.
Write it as a table in the day's decision file; commit (not paper/), push, end the
turn.
```
