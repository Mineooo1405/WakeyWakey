# Delivering wakey events to a non-dsh agent (GitHub Copilot / DenseAnalysis)

The project monitor (`wakey monitor`) writes monitor events to `<wakey dir>/state/events.jsonl`
with `target=<consumer>` instead of a dsh session. Two small pieces deliver them to an agent that
does not run the dsh plugin: an MCP server over ssh and a Copilot Stop hook. The dsh plugin
ignores events whose `target` is not a dsh session, so both can run side by side.

## Monitor rules

`wakey monitor` takes `--rules rules.json`; the rules file is uploaded to
`<wakey dir>/state/rules/<project>.json` before the monitor starts. Every rule has
`enabled` (default off except `container_exited`; legacy `queue_empty`/`stall` stay on when there is
no `rules` key), `once per episode` with re-arm, and a
per-rule wake cap (`cap_per_rule_per_hour`, default 3). Legacy `--empty-min/--stall-min` flags
keep working when the rules file has no `rules` key.

| rule | key | default | fires when |
|------|-----|---------|------------|
| queue_empty | `empty_min` | 10 | no matching running container for N min; re-arms when one appears |
| stall | `stall_min` | 30 | a matching container runs, all its GPUs are 0 %, and no new log line for N min |
| log_silent | `silent_min` | 60, off | CPU-only (or unknown-GPU) matching container with no new log line for N min |
| watcher_dead | `pid_file`, `process_pattern`, `max_age_min` | off | pid gone (or not the named process) for `max_age_min` |
| eta_exceeded | `expected_min` (number or per-name map), `factor` 1.5 | off | container ran longer than expected × factor |
| early_error | `patterns` | `Traceback`, `loss.*nan`, `CUDA out of memory`, `Killed` | a regex matches a new log line of a matching container |
| disk_low | `path` "/", `min_free_gb` 50 | off | `df` free space below the threshold |
| oom_killed | — | off | `docker inspect` shows OOMKilled on a matching container |
| restarting | — | off | `docker inspect` shows Restarting on a matching container |
| container_exited | — | on | a matching container stopped running: exit code + last 20 log lines; "exit code unknown (container removed)" when `--rm` made it vanish |
| results_ready | `globs` | off | a glob under the listed paths matches (read-only `stat`) |

Read-only inputs only: `docker ps` names are read first and used as the filter, `docker inspect`
and `docker logs` run only for matching containers, and `nvidia-smi` utilization is queried only
for the GPUs mapped to those containers. Nothing is printed or logged about other users'
containers.

## MCP server (portable Copilot config)

The Copilot harness (VS Code Chat with a DeepSeek model through the Copilot provider) reads a
workspace-root `.mcp.json` with a top-level `mcpServers` object, not `.vscode/mcp.json` (that is
the deprecated Local format; eligible entries are only forwarded). Put this at the workspace root:

```json
{
  "mcpServers": {
    "wakey-lab": {
      "type": "stdio",
      "command": "D:\\WakeyWakey\\.venv\\Scripts\\wakey.exe",
      "args": ["mcp", "--remote", "lab", "--consumer", "denseanalysis"],
      "tools": ["*"]
    }
  }
}
```

The same entry in the editor-managed `.vscode/mcp.json` format (works only while the editor
forwards it to the Copilot harness):

```json
{
  "servers": {
    "wakey-lab": {
      "type": "stdio",
      "command": "D:\\WakeyWakey\\.venv\\Scripts\\wakey.exe",
      "args": ["mcp", "--remote", "lab", "--consumer", "denseanalysis"]
    }
  }
}
```

The server serves `wait_for_event`, `list_jobs`, `job_digest` for that consumer only, keeps a
per-consumer cursor in `remote-cursors.json`, and reads the lab stream directly over ssh, so no
dsh plugin is involved.

## Copilot Stop hook

The Copilot harness reads `.github/hooks/*.json` (workspace) or `~/.copilot/hooks/` (user). On
`agentStop` the command receives the event JSON on stdin (`stop_hook_active`, `cwd`,
`session_id`, `transcript_path`, …) and returns `{"decision": "block", "reason": "<digest>"}` on
stdout to force another turn; with no pending event it returns nothing and the turn ends. The
`stop_hook_active` flag is respected, so it never holds two turns in a row.

```json
{
  "version": 1,
  "hooks": {
    "agentStop": [
      {
        "type": "command",
        "command": "D:\\WakeyWakey\\.venv\\Scripts\\wakey.exe hook stop --wait 50 --remote lab --consumer denseanalysis",
        "timeoutSec": 70
      }
    ]
  }
}
```

`--wait 50` holds the turn for up to 50 s; `timeoutSec` is 70 s so the hook itself is not cut
short. `--format exit2` switches to the Claude-style contract (exit 2 + digest on stderr) for a
harness that expects it.

## Measured Copilot tool-call limit

A probe MCP server (`.tmp/copilot-probe/probe_mcp.py`) served `wait_for_event(timeout_s)` and
logged every JSON-RPC message. From a throwaway workspace (`D:\WakeyWakey\.tmp\copilot-probe`)
with a 120 s and then a 590 s call: see the run log in `docs/copilot-delivery-results.md`.
