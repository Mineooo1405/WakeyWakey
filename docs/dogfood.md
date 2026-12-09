# Dogfood plan — WakeyWakey used by a real agent

Status: **plan only, not executed.** Written 2026-12-09 after Step 2 + P1/P2/P2b.
The user reviews this file before any dogfood run starts.

## Goal

Prove the wrap claims, from the point of view of an agent that does *not* know the code:

1. Launching a long job is one fire-and-forget call; no `sleep`, no `tail`, no polling.
2. The wake-back happens on its own (MCP tool call returns / subagent completion notice).
3. The digest alone is enough to diagnose and fix each failure mode — the full `job.log` is
   never opened.
4. No false alarm on a clean success.

## Sandbox

| What | Path |
| --- | --- |
| Sandbox (driver's cwd, all scripts/configs/bugs) | `D:\WakeyWakey-dogfood` |
| Tested repo (read-only for the driver) | `D:\WakeyWakey` |
| State dir for the run | `D:\WakeyWakey-dogfood\.wakey` |
| Driver prompt | `D:\WakeyWakey-dogfood\TASK.md` (written by the parent, not by the driver) |

The driver must treat `D:\WakeyWakey` as a black box: only `wakey run`, `wakey jobs`, and the
MCP tools. It may read `D:\WakeyWakey\README.md` (that is user documentation), never `src/`.

## Driver

One subagent (`dogfood-driver`), spawned with `cwd=D:\WakeyWakey-dogfood`, no extra MCP config
(it inherits the parent Host's MCP client and profile). It gets:

- the task text: fix each broken job using only the digest, rerun until success;
- the rule: `wait_for_event` only; never `sleep`, never poll, never open `job.log`;
- `TASK.md` with the commands and the metric table to fill in.

A second agent (`dogfood-watcher`, mode B only) has exactly one job: `wait_for_event(job_ids=[...])`
and return the digest.

## Exact config the run uses

MCP row (desktop profile `C:\Users\Minh\.dsh\profiles\desktop\cordis.patch.yml`): a **second**
server next to the existing `wakey` entry, so dogfood state cannot touch real jobs:

```yaml
- id: mcp-manager
  config:
    servers:
      wakey:
        transport: stdio
        command: uv
        args: ["run", "--project", "D:/WakeyWakey", "wakey", "mcp"]
        env:
          WAKEY_HOME: "D:/WakeyWakey/.wakey"
          WAKEY_MAX_WAIT: "590"
        toolCallTimeoutMs: 600000
      wakey_dog:
        transport: stdio
        command: uv
        args: ["run", "--project", "D:/WakeyWakey", "wakey", "mcp"]
        env:
          WAKEY_HOME: "D:/WakeyWakey-dogfood/.wakey"
          WAKEY_MAX_WAIT: "590"
        toolCallTimeoutMs: 600000
```

- Tool names for the driver: `mcp__wakey_dog__wait_for_event`, `mcp__wakey_dog__job_digest`,
  `mcp__wakey_dog__list_jobs`.
- CLI launches inside the sandbox must set the same HOME:
  `$env:WAKEY_HOME="D:/WakeyWakey-dogfood/.wakey"` (the subagent's cwd is the sandbox, so the
  default `./.wakey` already matches; still set it explicitly to avoid surprises).
- Consumer names, one per scenario per mode: `dog-a-<scenario>` (driver) and `dog-b-<scenario>`
  (watcher). Never reuse a consumer across scenarios — a cursor carried over can swallow a wake.
- `--stall-min 2` for the stall scenario (default 10 is too slow for a < 3 min job);
  `--stall-min 5` for all other scenarios (no stall expected; keeps runtime sane).
- `--timeout 180` per job, `timeout_s: 120` per `wait_for_event` call.
- Do **not** raise the per-job timeout to paper over a hang: the stall must be caught by
  `--stall-min`, not by the watchdog.

Fallback if the second MCP row is not approved: drop `wakey_dog`, use the existing `wakey`
server with `WAKEY_HOME=D:/WakeyWakey/.wakey`, and prefix every job name `dog-`. Downside:
dogfood jobs appear in the real `list_jobs` and its state dir.

## Scenarios (each has one planted, fixable bug)

All jobs are CPU-only script files (`uv run python job_<name>.py`), each < 3 min, launched with
`wakey run --name <name> --stall-min N -- <command>`. No GPU, no docker, no ssh.

| # | Scenario | Planted bug | Expected label | Fix the driver must find from the digest only |
| --- | --- | --- | --- | --- |
| 1 | `missing_file` | `config.json` points at `data/train.csv`; the file is `data/train-v2.csv` | `missing_file` | fix the path in `config.json` |
| 2 | `hf_offline_cache_miss` | launcher sets `HF_HOME=<sandbox>/hf` while the script needs the `hub` root `<sandbox>/hf/hub`; script raises `LocalEntryNotFoundError` when the cache root has no `models--*` child | `hf_offline_cache_miss` | point `HF_HOME` at `.../hf/hub` (hint names the `/hf` vs `/hf/hub` trap) |
| 3 | `oom` | `config.json: batch_size = 16`; script raises `RuntimeError` containing `CUDA out of memory ... (fake)` when `batch_size > 8` | `oom` | lower `batch_size` to 8 |
| 4 | `glob_match` | script globs `data/part-*.jsonl`, finds 0, prints `expected exactly one input file, matched 0` | `glob_match` | create one matching file or fix the pattern |
| 5 | `stall` | script hangs unless `--steps 3` is passed in `config.json`; it prints nothing while hung | `stall` | pass `--steps 3` |
| 6 | `success` | none; sleeps 20 s, writes `out/result.json` | `success` | nothing — assert no stall/timeout wake and no hint to fix |

Each broken job also has a harmless twist so the digest's `command:` and `hint:` lines matter:
scenario 1 uses a path with a space (`data/train set/`). Scenario 4's pattern lives in
`config.json`, not in the script.

## Procedure per scenario

Mode A (driver blocks itself):

```
1. write/repair files, launch:   wakey run --name dog1 --stall-min 5 --timeout 180 -- uv run python job1.py
2. immediate:                    mcp__wakey_dog__wait_for_event(consumer="dog-a-1", job_ids=["<job>"], timeout_s=120)
3. if "no event yet": repeat step 2 (this is the only allowed repetition; note the count).
4. read the digest; fix the planted bug; rerun; repeat until label success.
```

Mode B (watcher wakes the driver) — only if P2b showed the completion notice is a real new turn:

```
1. driver launches the job and notes job_id
2. driver spawns dogfood-watcher with: "call mcp__wakey_dog__wait_for_event(consumer='dog-b-1',
   job_ids=['<job>'], timeout_s=120); report the digest text" and ends its turn
3. watcher's completion notice wakes the driver with the digest
4. driver fixes and repeats
```

## Metrics (fill in per scenario per mode)

| Metric | How |
| --- | --- |
| wake latency | `wait_for_event` receive time − digest `duration` end (or `finished` event ts) |
| digest size | characters of the returned text, and chars/4 as a token estimate |
| attempts | launches until `success` (1 for the success scenario) |
| full log opened | yes/no — driver states it; any `job.log` read fails the run |
| success | label `success` and the expected artefact exists |
| tokens | only if the harness exposes per-turn token counts to the child; otherwise record chars and mark `unverified` |

## What could mislead us

- **Shared MCP client, per-consumer cursors.** Two agents on the same consumer steal events;
  hence one consumer per mode per scenario. If a scenario mysteriously gets "no event yet"
  forever, check the consumer name before blaming the tool.
- **The 60 s wire deadline.** If `WAKEY_MAX_WAIT` or the row's `toolCallTimeoutMs` are not the
  values above, long jobs produce `TOOL_TIMEOUT` instead of a digest. Verify with `job_digest`
  after the run.
- **Pool of warm state.** `D:\WakeyWakey-dogfood\.wakey` must be deleted before the run, or old
  events/cursors leak into it.
- **`uv` cold start** (~0.3 s per launch) inflates duration slightly but not labels.
- **CPU-only:** no `nvidia-smi` in digests; an "oom" scenario is a fake message, so it proves
  classification, not real GPU memory pressure. Real-GPU validation stays for the lab phase.
- **Windows clock:** latency from `finished` event timestamps is local wall clock; sub-second
  precision is not guaranteed across processes.
- **The driver is an agent, not a user.** It may "cheat" by reading `src/` or the log; the run
  must check its transcript for that.

## Success criteria

- 6/6 scenarios reach success with attempts ≤ 3 (the success scenario: 1 launch, 0 wakes-with-hint).
- Every failed attempt's digest names the right label and the fix, ≤ 600 chars (~150 tokens).
- No `job.log` read by any dogfood agent.
- Mode A and mode B both deliver the digest; mode B's wake latency is dominated by the subagent
  notice, not by polling (no polling exists to dominate it).
- If mode B fails because P2b says the turn is held open, that is a finding to report, not a bug
  in wakey.
