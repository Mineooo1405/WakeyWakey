# wakey

Wake a coding agent when a long job finishes, fails, stalls or is lost — and hand it a short digest
instead of a log to read. The agent stops polling (`sleep` + `tail`) and starts again exactly when
there is something to do.

**Current release: v0.4.0 (2026-12-30).** It adds observe-only project self-service (safe first
config, `wakey up`, job-family hot reload), routing/undeliverable-event fixes, and run identity by
immutable container ID. The CPU-only self-service live acceptance run passed. This is not a claim
that GPU dispatch is available, and operator `project widen` was not live-tested. The final
release step was docs-only, so the package metadata intentionally still reports version 0.3.0.
See [CHANGELOG.md](CHANGELOG.md), [docs/self-service.md](docs/self-service.md) and
[docs/USAGE.md](docs/USAGE.md).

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

The 2026-12-30 self-service run on the CPU-only `mock` project passed R01–R12. A received
`progress_check` seq 685 and `exception` seq 686; B received `completed` seq 687 after takeover,
with no duplicates. The earlier v0.3.0 lab matrix (M00–M07, M10–M15; M08/M09 deliberately
dropped) remains recorded in [docs/USAGE.md](docs/USAGE.md). `project widen` is not live-tested.

| feature | status in v0.4.0 | evidence |
| --- | --- | --- |
| observe-only project onboarding: `project init --observe`, `wakey up`, `family add`, hot reload | working live | R01–R12 in `docs/self-service-live-test-plan.md`; `tests/test_selfservice.py` |
| operator `project widen` / launcher resources | unit-tested only, **not live-tested** | `tests/test_selfservice.py`; `docs/self-service.md` |
| event routing by project registration; project/target on emitted events; undeliverable problem surfacing | fixed; unit, real-code end-to-end and lab replay coverage | `plugin/test/bridge.test.mjs`, `tests/test_wake_rules_e2e.py`, `tests/test_health.py` |
| local supervisor, digest, redaction, classification, `--expect` | working | `docs/self-wake-results-2026-12-09.md`; `tests/test_artefacts.py`, `tests/test_cli_run.py` |
| remote install, `remote run/watch/stream`, server guard + audit | working (lab transport from v0.2.0) | `docs/lab-results-2026-12-10.md`; server tests |
| project monitor rules and digest evidence | working; selected rules exercised in the live mock matrix | M00–M07, M10–M15 in `docs/USAGE.md` §j; `tests/test_monitor.py` |
| smoke-only daemon, `wakey submit --cpu-only`, no external watcher | working live | M00–M07, M10–M15; `tests/test_daemon.py` |
| clean-success hold/release, one delivery across daemon restarts and crash recovery | working live for normal/restart paths; crash window covered by tests | M10–M14; `tests/test_monitor.py`, `tests/test_daemon.py` |
| project registration, pin/workspace guard, per-job wake names and notes | working | M03/M05/M07 and B handoff; plugin/Python tests |
| multi-host stream ownership, live session heartbeat, delivery to the owning host | working (two-process bridge tests); health toast drill M15 | `plugin/test/`, M15 in `docs/USAGE.md`; `tests/test_health.py` |
| logs saved from both stdout and stderr before daemon removal | working live | M03/M05/M07; `tests/test_daemon.py` |
| launched container refused to start | terminal `launch_failed`, one immediate non-held wake, no retry | M00; `tests/test_daemon.py` |
| mid-job `progress_check` on an adopted CPU row | working live, including short positive expectations | seq 685 (R07), `trace_progress` 7/70; `tests/test_checkpoint.py`, `tests/test_daemon.py` |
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

## Start a new project (observe-only)

The project agent's normal path is observe-only and needs no operator round trip for the first
safe config, registration or coverage. Run from a real workspace under `D:\workspace` in the
project session's own shell (with its own `DSH_SESSION_ID`):

1. **Generate the local observe-only config.**

   ```powershell
   $w = 'D:\WakeyWakey\.venv\Scripts\wakey.exe'
   $ws = 'D:\workspace\MyCPU'
   Push-Location $ws
   & $w project init --observe --project demo_cpu --container-prefix demo_cpu_ --remote lab --repo $ws
   & $w project validate $ws\wakey.project.json
   Pop-Location
   ```

   `--observe` writes locally without an SSH probe. The generated config has
   `permissions.submit=false`, no mounts, `images.allow=[]`, `gpus.allowed=[]`,
   `gpus.max_concurrent=0`, no plans, the `default` family at 10 minutes / 0.01 GB and poll 10.
   Do not hand-edit it into a launcher; `--images`, `--gpus`, mounts and launcher families are
   refused with `--observe`. The exact fields are in
   [docs/self-service.md](docs/self-service.md#first-config-observe-only-bootstrap).
2. **Start coverage from that workspace.** Run `& $w up --project demo_cpu`. `up` checks this
   live session and workspace, publishes only the safe first baseline (or later added job
   families), starts one `observe` daemon only when none is alive, registers this session and
   waits for `coverage ready`. It never launches or removes containers and never takes submit
   rights. Repeating `up` reuses the observer; a new session's `up` takes over the route. Never
   hand-edit registration or pin files.
3. **Add coverage for each job family.**
   `& $w family add --project demo_cpu --match train_ --steps 1000 --expect-min 180 --progress-at 0.1`.
   The live observer hot-reloads classification and progress settings, keeping its daemon id and
   running containers. Omit `--progress-at` to leave progress checks off for short jobs; an
   explicitly configured positive short expectation is honored.
4. **Run and receive wakes.** The agent may start its own labelled `demo_cpu_*` CPU container.
   The observer adopts it by container identity and sends real progress/failure/completion wakes.
   Adopted containers are left in place for inspection; the agent notes each wake once, checks
   the logs/result and starts the next job. `wakey submit` is refused at this stage.
5. **Only the human operator widens a project.** To enable launcher resources, the user reviews
   the local file and runs `project widen` in an ordinary PowerShell **outside** an agent session
   (the CLI refuses when `DSH_SESSION_ID` is set). After the user says it is done, the agent runs
   `wakey up` again from the same workspace. **`project widen` has not been live-tested**; this
   release's live evidence stays observe-only. GPU jobs through `wakey submit` remain unavailable.

Full contract: [docs/self-service.md](docs/self-service.md). The completed `mock` run and its
evidence: [docs/self-service-live-test-plan.md](docs/self-service-live-test-plan.md). Lab-changing
commands still need the user's explicit approval; removing an adopted container is an operator
action after its logs have been saved — WakeyWakey does not delete it.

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
