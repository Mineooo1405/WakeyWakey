# wakey

Wake a coding agent when a long job finishes, fails, stalls or is lost — and hand it a short digest
instead of a log to read. The agent stops polling (`sleep` + `tail`) and starts again exactly when
there is something to do.

```
laptop                                    lab (optional, over ssh)
┌──────────────────────────┐              ┌───────────────────────────────────┐
│ dsh plugin (wakey-dsh)   │  events  ←   │ wakey.pyz: supervisor / monitor / │
│  journal, caps, wake     │  (ssh)       │ daemon, events.jsonl, audit.log   │
│ MCP server (7 tools)     │  jobs   →    │ queue rows, containers (labelled) │
└──────────────────────────┘              └───────────────────────────────────┘
```

- **Jobs.** `wakey run` supervises a local command; `wakey remote run` launches on a server where
  the job outlives the app. `wakey submit` puts a job in a project queue that a project daemon
  dispatches.
- **Events.** One JSON line per event in `<wakey dir>/events.jsonl` (server) or `.wakey/events.jsonl`
  (laptop). Each carries status, exit code, a failure label, the key log lines and a digest.
- **Wakes.** The dsh plugin turns an event into one message in the session that launched the job
  (`agent-followup` when idle, `agent-steer` when busy), coalesces events within 5 s, caps 3 wakes
  per hour per (rule, container) and 20 per session.
- **Routing.** `<wakey home>/registrations.json` is the project's ownership record. Both
  `wakey register --project <project>` and `wakey pin <project> <session>` write it; the pin and
  workspace `session.json` are compatibility copies. `pin --list`, `wakey health` and the plugin's
  canonical reader all use the ownership record, and `health` reports PROBLEM if a copy disagrees.
  Without a record, a `workspace:` wake keeps the live session that took the project's last wake
  (sticky) or the newest live session in that workspace. Every switch is logged as `route: …`.
- **Journal.** Every wake is recorded (`journal/<job>.md` + `INDEX.md`); the agent replaces the
  automatic entry with `wakey_note`.

## Status

| feature | status | evidence |
| --- | --- | --- |
| local supervisor, digest, redaction, classification | working | `docs/self-wake-results-2026-12-09.md` (9 cases) |
| `--expect` artefact check | working | `tests/test_artefacts.py`, `tests/test_cli_run.py` |
| remote install, `remote run/watch/stream`, server guard + audit | working | `docs/lab-results-2026-12-10.md` (L1–L12) |
| project monitor and its rules | working | wakes on the lab 2026-12-12 … 12-14, `tests/test_monitor.py` |
| daemon, restart-gap reconcile | working | an exit during the restart gap is reported once, from the project cursor; tests/test_daemon.py |
| daemon, shadow mode (decisions only) | running on the lab since 2026-12-14 16:34Z, replacing the smoke-only daemon | 2026-12-12 … 12-14 shadow logs, `tests/test_daemon.py` |
| daemon, smoke-only (launches family `smoke`) | working | 3 smoke jobs launched, woke and removed 2026-12-14 05:05–05:09Z (events #132–#134), `tests/test_daemon.py` |
| daemon, live (GPU jobs, plan gate) | planned | no launch path for GPU families yet |
| mid-job `progress_check` rule (old `checkpoint` name still read) | working (tested, no live wake yet) | `tests/test_checkpoint.py`, replay of recorded logs |
| journal, MCP tools, playbooks | working | `tests/test_journal.py`, `tests/test_mcp*.py`, `tests/test_playbook.py` |
| delivery to a non-dsh agent (MCP + Stop hook) | working, measured | `docs/copilot-delivery-results.md` |
| local job survives the app closing | no (by design) | one `lost` wake on the next start |

## Quick start

```
uv sync                                             # python 3.10+, standard library only
wakey install                                       # dsh plugin + MCP row (backs up profile files)
wakey install --remote lab                          # optional: server pieces to an ssh alias
wakey doctor                                        # env, rows, plugin, remote health
wakey health                                        # one line: OK, or the laptop/plugin problem
# then restart the dsh app so the plugin loads

wakey run --name train --expect 'ckpt/*.pt' -- python train.py
wakey remote run lab --cmd-file run.json --name train
wakey jobs
```

A real delivered digest (lab, 120 s failing job):

```
wakey job j20261210-030543-cee1 (l1)
status: failed  exit: 1  duration: 120.2s  label: unknown_failure
hint: no known pattern matched: read the tail and add a rule if this repeats
cmd: sh -c sleep 120; exit 1
```

## Docs

- `docs/USAGE.md` — the full guide: install, project file, modes, command reference, MCP tools,
  the AGENTS.md template, prompts, troubleshooting.
- `docs/queue-design.md` — queue and daemon design, field by field.
- `docs/playbooks.md` — wake-time instructions for chosen failure labels.
- `docs/known-issues.md` — current limits and their workarounds.
- `AGENTS.md` — binding safety rules for every agent and server command (sections 0–6).

Windows note: a local job does not outlive the app (tray → Quit kills it); you get one `lost` wake
on the next start instead of a silent loss. Lab jobs are unaffected.

Tests: `uv run pytest`, `node --test plugin/test/`. Both suites refuse file I/O against live
project workspaces or this checkout's real `.wakey` state; test fixtures use temporary
directories only.
