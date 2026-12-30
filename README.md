# wakey

Wake a coding agent when a long job finishes, fails, stalls or is lost — and hand it a short digest
instead of a log to read. The agent stops polling (`sleep` + `tail`) and starts again exactly when
there is something to do.

**Current release: v0.3.0 (2026-12-29).** This is the CPU-only project wake surface that completed
the live mock acceptance matrix; it is not a claim that GPU dispatch is available. See
[CHANGELOG.md](CHANGELOG.md) and [docs/USAGE.md](docs/USAGE.md).

```
laptop                                    lab (optional, over ssh)
wakey-dsh plugin: journal, caps, wake  ←  events  ──  daemon / monitor / queue
MCP server: wait, inspect, note, submit    ─→ jobs     wakey.pyz, labels, audit, logs
```

- **Jobs.** `wakey run` supervises a local command. `wakey remote run` launches one on a server.
  A project queue accepts `wakey submit` rows; the project daemon runs in `--shadow` or
  `--mode smoke-only`. The latter launches only `smoke_*` rows of family `smoke` on CPU.
- **Events and alarms.** One JSON line per event (`events.jsonl`) carries the exit code, label,
  evidence, digest and, for a daemon-handled exit, saved-log paths. On a normal exit the daemon
  saves stdout and stderr (newest 1 MiB each) before removing only its own `smoke_*` container.
- **Routing.** `registrations.json` is the canonical project owner. A session registers itself with
  `wakey register --project P`; only a live session in the matching workspace is accepted. Pins and
  workspace `session.json` remain compatibility copies. A new registration retires the old session.
- **Delivery.** One live owner reads the lab stream; short-lived or secondary hosts stay available
  and take over when the owner disappears. Events are delivered once overall to the session hosted
  by the live bridge. Clean successes follow `wake_policy` (`wake` by default, `max_hold_min` 30;
  explicit `hold` buffers them until drain, failure or timeout); caps are 3/hour per rule+job and
  20/hour per session, with 5 s coalescing.
- **Health.** `wakey health` reports OK or PROBLEM. Repeated reconnects with no stable stream for
  10 minutes produce one PROBLEM toast; a later recovery produces one recovery toast. Only the
  stream owner evaluates and updates health episodes.

## Status

Evidence for the 2026-12-29 release is the lab mock run on the CPU-only `mock` project: all listed
rows passed — M00–M07 and M10–M15. M08/M09 were deliberately dropped, and the rest of the rule
surface remains unit/integration-tested rather than live-tested.

| feature | status in v0.3.0 | evidence |
| --- | --- | --- |
| local supervisor, digest, redaction, classification, `--expect` | working | `docs/self-wake-results-2026-12-09.md`; `tests/test_artefacts.py`, `tests/test_cli_run.py` |
| remote install, `remote run/watch/stream`, server guard + audit | working (lab transport from v0.2.0) | `docs/lab-results-2026-12-10.md`; server tests |
| project monitor rules and digest evidence | working; selected rules exercised in the live mock matrix | M00–M07, M10–M15 in `docs/USAGE.md` §j; `tests/test_monitor.py` |
| smoke-only daemon, `wakey submit --cpu-only`, no external watcher | working live | M00–M07, M10–M15; `tests/test_daemon.py` |
| clean-success hold/release, one delivery across daemon restarts and crash recovery | working live for normal/restart paths; crash window covered by tests | M10–M14; `tests/test_monitor.py`, `tests/test_daemon.py` |
| project registration, pin/workspace guard, per-job wake names and notes | working | M03/M05/M07 and B handoff; plugin/Python tests |
| multi-host stream ownership, live session heartbeat, delivery to the owning host | working (two-process bridge tests); health toast drill M15 | `plugin/test/`, M15 in `docs/USAGE.md`; `tests/test_health.py` |
| logs saved from both stdout and stderr before daemon removal | working live | M03/M05/M07; `tests/test_daemon.py` |
| launched container refused to start | terminal `launch_failed`, one immediate non-held wake, no retry | M00; `tests/test_daemon.py` |
| mid-job `progress_check` on an adopted CPU row | working | M06; `tests/test_checkpoint.py` |
| journal, MCP tools, playbooks | working; report-only for smoke | `tests/test_journal.py`, `tests/test_mcp*.py`, `tests/test_playbook.py` |
| delivery to a non-dsh agent (MCP + Stop hook) | working, measured | `docs/copilot-delivery-results.md` |
| daemon `--shadow` | working (decisions only, launches nothing) | `tests/test_daemon.py`; DenseAnalysis was retired 2026-12-28 |
| **GPU jobs through `wakey submit` (live/owner mode)** | **not available** | no GPU dispatch path; `--shadow` and `--mode smoke-only` only. Plan/config validation exists but is not a live launcher. |
| **alerts while the app is closed or the PC sleeps** | **not available** | no bridge runs then. Server events wait in the stream; local held rows wait on disk and can arrive late after reopen/wake. |
| local job surviving app quit | not available (by design) | one `lost` wake at the next start; lab jobs are unaffected |

At `poll: 10`, a job wake normally arrives within about 25 s of its event. `daemon-launched`
`smoke_*` containers are removed only after their logs are saved; **adopted containers are not
removed by WakeyWakey** — they remain for inspection and operator cleanup. Containers for which
log saving failed are also deliberately retained.

## Quick start

```
uv sync                                             # Python 3.10+, standard library runtime
wakey install                                       # dsh plugin + MCP row (backs up profile files)
wakey install --remote lab                          # optional lab extension
wakey doctor
wakey health
# restart the dsh app after a plugin change

wakey run --name train --expect 'ckpt/*.pt' -- python train.py
wakey remote run lab --cmd-file run.json --name train
wakey jobs
```

See [docs/USAGE.md](docs/USAGE.md) for the command reference and a real digest example.

## Start a new project

The short version, for a CPU-only project with no external watcher. Use a real workspace under
`D:\workspace`; full field descriptions and a complete validated example are in
[docs/USAGE.md §b](docs/USAGE.md#b-a-new-project).

1. **Init locally.** In the project workspace, with the pinned image ID and your real mounts:

   ```powershell
   $w = 'D:\WakeyWakey\.venv\Scripts\wakey.exe'
   $ws = 'D:\workspace\MyCPU'
   Push-Location $ws
   & $w project init --project demo_cpu --remote lab --repo $ws `
       --container-prefix demo_cpu_ --cpu-only --workdir /data/michael/MyCPU `
       --mount-ro /data/michael/MyCPU:/data/michael/MyCPU `
       --target 'workspace:D:\workspace\MyCPU' `
       --images sha256:4547a58e79e750194d9ce14661e9e292b23a3bba90170c445cdfdfb0bbee5139 `
       --family smoke:10:0.1 --family probe:62:5 --default-family smoke
   Pop-Location
   ```

2. **Edit `wakey.project.json`.** Check `repo`, `target`, `workdir`, every mount and `images.allow`.
   Set `monitor.poll` (10 for this workflow), `monitor.target` to the same workspace target, and
   each family's timeout, memory/concurrency and `progress_check_at`; `gpus.allowed` stays `[]`.
   Leave `external_watcher.watchers` empty. Run `wakey project validate $ws\wakey.project.json`.
3. **Register the session.** From an agent shell whose cwd is `$ws`, run
   `wakey register --project demo_cpu`. It reads its own `$env:DSH_SESSION_ID`, verifies the live
   session and workspace, and makes that session the project recipient. A replacement session
   registers again; never hand-edit registration or pin files.
4. **Start one daemon after the user approves lab writes.** Push the validated config with
   `wakey project push --remote lab $ws\wakey.project.json`, then run
   `wakey remote daemon lab --project demo_cpu --mode smoke-only --poll 10`. There is no external
   watcher: the project-prefix containers are the queue, and `queue_empty` is counted only from
   the last one ending.
5. **Run the loop.** Submit a short `smoke_*` CPU row (`wakey submit ... --family smoke --cpu-only`)
   or, with the user's approval, submit a non-smoke CPU row and have the agent start its own
   matching, labelled project-prefix container. The daemon adopts that row; smoke-only does not
   launch or remove adopted containers. The agent records the work, ends its turn, receives the
   wake digest and job name, saves a note, checks the result/logs, then starts the next job. It
   does not poll or `sleep` waiting for completion. If no stable wake has arrived by the ETA plus
   the agreed grace period, check status once and report.

Lab-changing commands (config push, daemon start/stop, container start/remove) need the user's
explicit approval for that project. Removing an adopted container is an operator action after its
logs have been inspected/saved — WakeyWakey does not delete it.

## Docs

- [docs/USAGE.md](docs/USAGE.md) — install, project file, modes, command/MCP reference, templates,
  prompts, troubleshooting, and the completed v0.3.0 mock acceptance record.
- [CHANGELOG.md](CHANGELOG.md) — changes since v0.2.0.
- [docs/HANDOFF.md](docs/HANDOFF.md) — current release state and next steps.
- [docs/known-issues.md](docs/known-issues.md) — open limitations only.
- [docs/queue-design.md](docs/queue-design.md), [docs/playbooks.md](docs/playbooks.md).
- [AGENTS.md](AGENTS.md) — binding safety rules for agents and server commands.

On Windows a local job does not outlive the app: you get one `lost` wake on next start instead of
a silent loss. Lab jobs keep running. No toast or agent wake is delivered while the app is closed
or the PC sleeps; the event stays on the server and is delivered when the bridge resumes.

Tests: Python 3.12 and Python 3.10 (`python -m pytest` in each environment) and
`node --test plugin/test/`. The suites refuse file I/O against live project workspaces or this
checkout's real `.wakey` state; fixtures use temporary directories only.
