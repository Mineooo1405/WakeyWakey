# wakey

Wake a coding agent when a long job ends, fails or stalls — and hand it a short error digest
instead of a long log, so the agent never has to `sleep` + `tail` again.

## Install (dev)

```
uv sync
uv run wakey --help
```

Runtime is the Python standard library only; Python >= 3.10, Windows and Linux.

## Use

```
# run a job under a detached supervisor (returns immediately)
uv run wakey run --name train --stall-min 5 --timeout 3600 -- python train.py

# watch a process that was started elsewhere
uv run wakey watch --pid 4021 --log /data/runs/train.log --stall-min 10

# inspect
uv run wakey jobs
uv run wakey digest <job-id>
```

State lives in `WAKEY_HOME` (default `./.wakey`):

```
.wakey/
  jobs/<job-id>/
    spec.json     argv, cwd, env whitelist, thresholds
    meta.json     status, pid, exit code, label, hint, timing
    job.log       combined stdout+stderr
    events.jsonl  append-only events with dense seq numbers
  cursors/<consumer>.json   per-consumer delivery cursor
```

Events: `started`, `stall`, `timeout`, `finished`. `wait_for_event` advances the consumer's cursor,
so each event is delivered exactly once per consumer.

## MCP server

```
uv run --project D:/WakeyWakey wakey mcp
```

stdio JSON-RPC, tools: `wait_for_event(timeout_s, consumer, job_ids)`, `list_jobs`, `job_digest(job_id)`.
`wait_for_event` blocks at most `WAKEY_MAX_WAIT` seconds by default (default 50), then returns
`no event yet, N job(s) running, call again`. Keep `WAKEY_MAX_WAIT` ~10 s below the harness's
`toolCallTimeoutMs`. Two callers sharing one server stay isolated: pass a distinct `consumer`
name (default `mcp`), and optionally `job_ids` to wait only for those jobs — other jobs' events
stay undelivered for that consumer. An unknown id is an error, not a silent wait.

## Classifier labels

`success`, `stall`, `timeout`, `oom`, `killed`, `hf_offline_cache_miss`, `glob_match`,
`missing_file`, `docker_gpus_arg`, `import_error`, `guard_reject`, `exception` (uncaught Python
exception with no more specific rule), `unknown_failure`.
Each label carries one-line fix hint (see `src/wakey/classify.py`). The error line is the final
`XxxError: message` line of a traceback when one exists, else the rule's matched line.

## Tests

```
uv run pytest
```

Covers every label with log fixtures, redaction, event cursors, digest shaping, and end-to-end
runs (failure, success, stall, timeout, watch-by-pid, MCP round-trip).

## Known agent-side failures

See `docs/known-issues.md` (e.g. PowerShell stripping quotes inside `python -c`).

Design decisions: `docs/decisions/`.
