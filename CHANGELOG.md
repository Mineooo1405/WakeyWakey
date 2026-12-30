# Changelog

## v0.4.1 — released 2026-12-30

Merged into `main`, pushed and tagged `v0.4.1`. The lab archive was rebuilt, uploaded and verified
as SHA-256 `66c9dd01926924a6ea2df60d3a6a2fe3fecfffa14a116cc56274e8d298fa5a10`
(225978 bytes, build `66c9dd019269`). The `v0.4.0` tag was not moved.

### Fixed

- **New observe-only projects now wake on hangs and early errors.** `wakey project init --observe`
  writes `stall` (30 min), `log_silent` (40 min), `early_error` and `disk_low` (the data root,
  50 GB) enabled, with `queue_empty` and `eta_exceeded` off. GPU containers are still identified
  from Docker inspect when `gpus.allowed=[]`; CPU and unknown-GPU containers use `log_silent`, so
  every adopted container is covered. `wakey up` prints the enabled rules and warns when neither
  `stall` nor `log_silent` is on.
- **Version metadata now reports 0.4.1.** `pyproject.toml`, `src/wakey/__init__.py`,
  `plugin/package.json` and `uv.lock` were updated together. The lab build was replaced by
  v0.4.1; the v0.4.0 tag remains unchanged.
- README, the self-service contract and HANDOFF now describe the rule defaults. The README refusal
  row records that a refused `wakey up` can be retried safely.

## v0.4.0 — 2026-12-30

The v0.3.0 tag covered the CPU-only lab wake surface. This release adds the observe-only
self-service onboarding path and closes two delivery/identity gaps found by real runs. It is
still CPU-only: operator `project widen` is implemented and unit-tested but **was not
live-tested**, and GPU jobs through `wakey submit` remain unavailable.

The live `mock` acceptance run passed R01–R12 on build `3ba99c8497bc`: A received seq 685
(`progress_check`, `trace_progress`) and seq 686 (`exception`, `fail_exception_s2`); B received
seq 687 (`completed`, `trace_progress`) after takeover, with no duplicates. The evidence and
terminal state are in `docs/self-service-live-test-plan.md`; current operating state is in
`docs/HANDOFF.md`.

### Added

- **Observe-only project self-service.** `wakey project init --observe` writes a valid local
  first config with `permissions.submit=false`, `gpus.allowed=[]`, `gpus.max_concurrent=0`, no
  mounts/images/plans, the default family and poll 10, without probing SSH. `wakey up --project P`
  validates the calling live session and workspace, atomically publishes only the allowed first
  baseline or new family rules, starts one `observe` daemon when none is alive (never launches or
  removes containers), registers that session and waits for `coverage ready`. Repeating `up`
  reuses the observer; a fresh session's `up` takes over its route. `wakey family add` hot-reloads
  classification/progress settings without restarting the observer or losing running jobs.
  Audit records cover `up`, `family-add`, registration and daemon config reload/refusal.
- **Operator widening boundary.** Only a human outside an agent session may run
  `wakey project widen`: the CLI refuses while `DSH_SESSION_ID` is set. It accepts only a
  reviewed local file, refuses to signal a live non-observer daemon, stops only exact
  observe/shadow observers through job-scoped STOP flags, waits for exit, then uploads and
  verifies the bytes. This path has unit coverage only and is **not live-tested**.
- **Build visibility and safe retired state.** Heartbeats/build lines let `wakey up` report
  `build: outdated` without restarting anything. Resume/archive handling preserves terminal
  audit records across daemon restarts.

### Changed

- **Default clean-success policy is wake, with a 30-minute hold timeout.** The plugin and
  `wakey policy` applies the same built-in defaults (`successes=wake`, `max_hold_min=30`).
  A config with only `max_hold_min` keeps waking; an explicit `"successes": "hold"` keeps buffering.
  `wakey up` prints the effective policy on one line after `coverage ready`.
- **Progress evidence prefers the explicit WAKEY loss field** when a mixed progress line also
  contains an older loss representation. Short explicitly configured positive expectations are
  honored; omit `--progress-at` (or set `progress_check_at: 0.0`) for short jobs that want none.

### Fixed

- **Progress checks no longer require a 30-minute expected runtime.** An explicitly configured
  `progress_check_at > 0` with a positive `expect_min` now fires for a short planned job too
  (for example the live `trace` family with `expect_min=12`). `smoke_*` names and jobs with no
  positive expectation remain exempt. Old checkpoint state does not suppress a new check; observe
  and smoke-only monitoring use the same checker, while only launching jobs is restricted.
- **Adopted run identity is the immutable Docker container ID.** A new container reusing an old
  name gets a new id-qualified row and never reopens the archived terminal row. Monitor/daemon
  exit claims and delivered markers are keyed by the full ID, survive restarts and second runs,
  and keep failed daemon launch cleanup scoped to containers the daemon itself launched. Tests
  cover name reuse after failure, restart during a second run, stale checkpoint state, and never
  removing a foreign container even when its name matches an old daemon-launched smoke row.
- **Event delivery no longer silently drops an event with an empty target.** Every emitted
  daemon/monitor event carries `project` and `target`; when an event has no target the plugin
  resolves the project's current registration. An event that still cannot be delivered is kept
  and logged with its reason, and `wakey health` reports it as a problem (`undeliverable=N`).
  Offline `session_replaced` courtesy notices are best effort and do not become permanent
  problems. Real-daemon-and-monitor end-to-end tests cover every wake rule and replay lab events
  683/684 (the regression where seq 683 never reached the registered session).
- Route-by-registration fixes also cover event id collisions and pending redelivery; the plugin
  never invents an event id. See `plugin/test/bridge.test.mjs`, `tests/test_wake_rules_e2e.py`,
  `tests/test_daemon.py` and `tests/test_health.py`.

## v0.3.0 — 2026-12-29

The first release with the CPU-only project wake path exercised end to end on the lab. All live
mock rows passed: M00–M07 and M10–M15. M08/M09 were dropped from the live matrix; the remaining
rule surface is covered by unit/integration tests. This release does **not** add GPU dispatch.

### Added

- **Wake routing by live project registration.** `wakey register --project P` records the caller's
  own live DSH session in the canonical `registrations.json`; `wakey pin`/`--remove`, the plugin,
  `wakey health` and registration audit share that record. A new registration retires the former
  session. A different workspace, a dead session, or pinning WakeyWakey for another project is
  refused with a reason; `--force` cannot bypass the WakeyWakey workspace rule.
- **Per-job wakes and notes.** Rule wakes such as `progress_check`, `log_silent`,
  `watcher_dead` and `queue_empty` carry the project job name when one exists; `wakey_note` accepts
  it. `watcher_dead` reports only pending jobs (first 10 plus a total/count), not finished ones.
- **Hold policy.** Clean successes can be held and released once on drain, failure or timeout
  (`wakey held`, `wakey policy`). Failures release held rows with the active wake rather than
  sending them twice. `wakey redeliver` sends chosen stream events to exactly one session without
  transferring the route or releasing held rows.
- **Multi-host stream ownership and health.** Each bridge keeps its own live-session record and
  heartbeat; readers merge the fresh records. Only the leased stream owner reads the lab and
  evaluates health, and ownership transfers when the old owner exits. Repeated reconnects with no
  stable stream for 10 minutes produce one PROBLEM episode and Windows toast, then one recovery
  toast. Every successful toast dispatch is logged, not just failures.
- **Project queue and smoke-only daemon.** Canonical project config v2, CPU-only families,
  validated mounts/images/resources, `wakey submit` dry-run preflight, project-scoped status and
  cancellation, and a single daemon in `--shadow` or `--mode smoke-only`. With no external watcher,
  any running matching project-prefix container resets the drain timer.
- **Adopted CPU jobs and progress checks.** A non-smoke CPU row started by the agent may be
  adopted by name/labels. The daemon can emit a real `progress_check` from logged steps, and saves
  both log streams on exit. Adopted containers are left in place for inspection and operator
  cleanup.
- **Observable failures.** Docker not starting a container closes the row as terminal
  `launch_failed`, sends one immediate non-held `launch_failed` wake with the Docker error and does
  not retry. It removes only a container verified by name, owner, project and job labels; a
  pre-existing name conflict is never removed. Exit 137 is `killed`, and Docker `OOMKilled=true`
  wins as `oom_killed`.
- **Mock acceptance kit.** `scripts/mock_scenarios.py` provides deterministic CPU scenarios; the
  corrected matrix/configs/procedure are in `docs/USAGE.md` §j. `scripts/m15_fake_stream_toast.mjs`
  is an isolated local stream-health/toast drill.

### Fixed

- `container_exited` is emitted by one monitor path for live exits, daemon close, restart
  reconciliation and corrections, keyed by full Docker container id. A second daemon start or a
  second restart does not repeat a delivered exit.
- Exit claims are durable: an ordinary claim is saved `pending` with its full event payload and a
  unique `exit_claim`; the default writer fsyncs before the claim becomes `done`. On restart, a
  matching line in `events.jsonl` is marked done without re-emitting, while a claim with no line is
  emitted once from the saved payload. This closes the crash window on both sides of the append.
- A daemon-launched job that stays running across monitor ticks is still closed by the daemon's
  archive path. The monitor no longer consumes its exit without logs. The daemon reads **both**
  stdout and stderr, saves each up to the newest 1 MiB under `<job>/container-logs/`, shows the
  paths in the digest, and refuses removal if the archive failed.
- Report `duration_s` and row `ended_at` from the container, not the detecting tick: Docker
  `StartedAt`→`FinishedAt`, else start→`docker events die`, else the observing tick. The TSV
  fallback is unchanged.
- Daemon-launched `container_exited` classification uses the saved stdout+stderr, so Python
  tracebacks are `exception` with a digest, and the standard `WAKEY ... loss=nan` line is
  `nan_loss`.
- Health episodes are owned by the stream owner; a short-lived non-owner cannot clear an episode
  and make an older host toast it again. Cleared tombstones avoid reopening without a real new
  observation and remain compatible with an older-version owner.
- Project onboarding: `project init` writes canonical config, validation reports the actual
  normalized summary, and the no-watcher CPU walkthrough avoids non-existent watcher paths.
- First-time defaults and docs: fixed grouped `--help`, added `wakey journal note`, stabilized
  guard tests against live workspaces, and corrected many schema/command examples.

### Compatibility and upgrade notes

- Runtime requirement remains Python ≥3.10 with no third-party runtime dependencies.
- The v0.4.0 tag is on the final docs commit after code commits `482eef4` and `4bf780d`. The last
  release step was explicitly docs-only, so `pyproject.toml`, `src/wakey/__init__.py`,
  `uv.lock` and `plugin/package.json` intentionally still report `0.3.0`; do not infer the
  release from `wakey --version`. The deployed/lab archive built from this code is
  `dist/wakey.pyz`, size 225521 bytes, SHA-256
  `3ba99c8497bc5ce02ddff1eb3b41549488fa0b3832707f941548e35be5758afe`.
- Restart the DSH app after installing this release's plugin. Existing configs keep reading legacy
  `migration.*` and `checkpoint_at`.
- The public tags before this release were v0.1.0 (Python package) and v0.2.0 (lab phase). This
  changelog spans everything after the v0.2.0 tag through v0.3.0.
- **Not in v0.3.0:** `wakey submit` jobs on GPUs in live/owner mode; alerts while the DSH app is
  closed or the PC sleeps. Events wait and can be delivered late when the app/bridge resumes.
  DenseAnalysis's daemon/route were retired on 2026-12-28 and are not part of this release's mock
  deployment.
