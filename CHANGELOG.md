# Changelog

## Unreleased

### Fixed

- **Progress checks no longer require a 30-minute expected runtime.** An explicitly configured
  `progress_check_at > 0` with a positive `expect_min` now fires for a short planned job too
  (for example the live `trace` family with `expect_min=12`). `smoke_*` names and jobs with no
  positive expectation remain exempt. Observe and smoke-only monitoring use the same checker;
  only launching jobs is restricted to smoke-only.

### Changed

- **Default clean-success policy is wake, with a 30-minute hold timeout.** The plugin and
  `wakey policy` now apply the same built-in defaults (`successes=wake`, `max_hold_min=30`).
  A config with only `max_hold_min` keeps waking; an explicit `"successes": "hold"` keeps buffering.
  `wakey up` prints the effective policy on one line after `coverage ready`.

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
- Restart the DSH app after installing this release's plugin. The plugin and Python package both
  report `0.3.0`; existing configs keep reading legacy `migration.*` and `checkpoint_at`.
- The public tags before this release were v0.1.0 (Python package) and v0.2.0 (lab phase). This
  changelog spans everything after the v0.2.0 tag through v0.3.0.
- **Not in v0.3.0:** `wakey submit` jobs on GPUs in live/owner mode; alerts while the DSH app is
  closed or the PC sleeps. Events wait and can be delivered late when the app/bridge resumes.
  DenseAnalysis's daemon/route were retired on 2026-12-28 and are not part of this release's mock
  deployment.
