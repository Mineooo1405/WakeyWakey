# HANDOFF — v0.4.1 released

Updated 2026-12-30 (Asia/Seoul). **v0.4.1 is released:** `fix/observe-default-rules` was merged into `main`, pushed and tagged `v0.4.1`; the lab archive was replaced after SHA-256 verification. `v0.4.0` was not moved. No live test was rerun. Dense daemon was not restarted: `da_rrq_lr1e5`, `da_rrq_lr5e6` and `da_rrq_lr2e5` were running at the 16:57 KST preflight, so it remains on the v0.4.0 build.

## v0.4.1 release changes

- `wakey project init --observe` now writes monitor rules. Enabled: `stall` 30 min, `log_silent`
  40 min, `early_error` with `DEFAULT_PATTERNS`, `disk_low` on the data root (default
  `/data/michael`) at 50 GB, and the default-enabled `container_exited`. Disabled: `queue_empty`
  and `eta_exceeded`; `watcher_dead`, `oom_killed`, `restarting` and `results_ready` remain off.
- A container's GPU assignment comes from Docker inspect (`HostConfig.DeviceRequests` or
  `Config.Env`), not from `gpus.allowed`; `stall` therefore covers GPU containers in an observe
  config with `gpus.allowed=[]`. CPU containers and containers with unknown GPU assignment are
  covered by `log_silent`; GPU containers are skipped by `log_silent` to avoid a second wake.
- `wakey up` prints one `rules: ...` line (the enabled rules in `rules.RULE_ORDER`) and appends
  `warning: neither stall nor log_silent is enabled; a hung container will not wake anyone` when
  both are off. The checks read the same project-derived monitor config as the daemon.
- `tests/test_wake_rules_e2e.py` drives a config written by the real `init --observe` through
  the real `Monitor.tick` (fake Docker) and real plugin (fake DSH session): a hung GPU container
  emits one `stall`, a hung CPU container one `log_silent`, an early error one `early_error`, and
  healthy slow GPU and CPU jobs logging every 10 minutes produce no event. It also asserts
  `gpus.allowed=[]` while `stall` still reports the GPU index from inspect.
- README now says Server problem is disk space below 50 GB, and in a new project all events are
  on except Progress check and No jobs left; `wakey up` prints the rules in use. Its refusal row
  reads: “Read the reason it prints, and report it. Some steps may already be done; running it
  again is safe.” Retry is safe because `_sync_config` uploads only
  changed bytes, `_up_flow` reuses an alive observer, registration and audit appends are
  idempotent, and `test_up_retry_after_coverage_refusal_reuses_started_observer` exercises it.
- `wakey --version`, `pyproject.toml`, `plugin/package.json` and `uv.lock` report 0.4.1 after `uv lock`.

## v0.4.1 release tests (2026-12-30)
CPython 3.12.15 and 3.10.22: full suite **784 passed, 2 skipped each** (786 collected; symlink and POSIX-only child SIGKILL). Node v26.13.1 `node --test plugin/test/*.mjs`: **141 passed**. Affected selfservice/project/wake-E2E modules: 139 passed.
## v0.4.1 release artifact
- `D:\WakeyWakey\dist\wakey.pyz`: 225978 bytes, SHA-256 `66c9dd01926924a6ea2df60d3a6a2fe3fecfffa14a116cc56274e8d298fa5a10`, build `66c9dd019269`; the lab copy matches at `/data/michael/wakeywakey/wakey.pyz`.
- The v0.4.0 tag stays on `c90d950`. Previous live-test evidence remains below; `widen` is still not live-tested. `wakey doctor` warns restart because `package.json` mtime is newer than the last plugin start; runtime JS is unchanged from v0.4.0.

## Previous release state (v0.4.0, finalized)

- **Tag:** `v0.4.0` is on the final docs-only commit on `main`. The last code commit is
  `4bf780d` (`Drop offline session_replaced notices as best effort`), after `482eef4`
  (`Route wakes by project registration and surface undeliverable events`). `v0.3.0..v0.4.0`
  contains the self-service onboarding, container-id identity, routing and policy changes.
- **At the v0.4.0 tag metadata still said `0.3.0`.** The v0.4.1 release now reports `0.4.1`.
- **Validated artifact at the v0.4.0 tag (historical):** size 225521 bytes, SHA-256
  `3ba99c8497bc5ce02ddff1eb3b41549488fa0b3832707f941548e35be5758afe`, build `3ba99c8497bc`.
- **Suites on v0.4.0 code:** CPython 3.12.15 `781 passed, 2 skipped`; CPython 3.10.22
  `781 passed, 2 skipped`; Node `tests 141`, `pass 141`, `fail 0`. The two Python skips are the
  Windows symlink guard and the POSIX-only SIGKILL child test. The final commit itself changes
  docs only.
- **Live evidence (2026-12-30):** observe-only self-service R01–R12 passed on `mock`; see
  `docs/self-service-live-test-plan.md` §5. A received seq 685 (`progress_check` for
  `trace_progress`) and seq 686 (`exception` for `fail_exception_s2`); B received seq 687
  (`completed` for `trace_progress`) after takeover. No duplicates. The observer was
  `d20261230-152827-0341`, build `3ba99c8497bc`, mode `observe`, poll 10 s; terminal config
  generation was **2** (`trace_` was kept when `fail_` was added, so generation stayed 2).
- **Not live-tested: `widen`.** `wakey project widen` is implemented and unit-tested, but the
  live plan never ran it and stayed observe-only. Do not describe widening or GPU launch as
  live-tested. GPU jobs through `wakey submit` remain unavailable. Adopted containers are not
  removed by WakeyWakey.

## Lab and routing after finalization

- **Mock is retired, with evidence kept.** Stopped only daemon `d20261230-152827-0341` through
  its job-scoped STOP flag and confirmed `alive=False`; removed its route with
  `wakey pin --remove mock` (the workspace copy became `{}`), so health reports
  `mock:retired`, not a problem. No mock container, queue row or log was removed:
  `mock_trace_progress` (exited 0), `mock_fail_exception_s2` (exited 1),
  `archived_mock_trace_progress_20261230` (exited 0) and
  `archived_mock_trace_progress_20261230b` (exited 0) remain. The mock queue keeps 26 terminal
  rows (1 cancelled, 1 launch_failed, 13 done, 11 failed); all logs and config remain. Do not
  start mock again without a new explicit request.
- **Dense moved to the validated build in observe mode.** Old daemon
  `d20261229-135307-ca7d` (pid 2825728) was stopped by its recorded id; status was allowed to
  reach `alive=False` before restart with the same config and poll 60. The first restart was
  smoke-only (`d20261230-154814-f78b`); on the user's correction it was stopped and the same
  config restarted with `--mode observe --poll 60`. Final daemon is
  `d20261230-155449-42ed`, pid 3319353, **mode `observe`**, build `3ba99c8497bc`, config sha256
  `7fb9ed5a31f1a574c682dc25e668580cb134e7d128144d74ae56c917fc279f6a`, project `dense`.
- **Why observe is compatible with `wakey up`:** `daemon.py` tick runs the same monitor
  rules/exit path and `_checkpoint` before any mode branch; `_dispatch` (the only launch path)
  runs only when `mode == "smoke-only"`, and the progress suppression is only for legacy
  `mode == "shadow"` or a shadow row. Thus observe sends the same monitoring wakes for adopted
  running jobs, starts nothing and removes nothing (dense has 0 active launched rows).
  `selfservice.py` `_non_observer` flags only alive modes outside `observe`/`shadow`, and
  accepts observe after the status check. Dense's local and lab config raw SHA-256 are both
  `7fb9…f6a`, so `_sync_config` sees identical bytes and uploads nothing; the final observe
  heartbeat advertises that same sha. `wakey health` reports `pin=dense:live`, `dense:alive` and
  `stream=lab:stable`, so a live DenseAnalysis session registered for dense would pass
  `_resolve`/`_check_live`/`_wait_daemon`/`_wait_coverage` and `wakey up --project dense` would
  be accepted. **The operator did not run `up` or register for dense.**
- **Why dense could not re-wake old work:** before starting it, the read-only preflight counted
  **0** possible wakes. No `da_*` container was running (both foreign running containers were
  untouched); dense had 543 terminal rows (464 done, 59 failed, 20 cancelled), 0 active, 0 with
  `container_id`; no dense pending/held wake; `dense.episodes.json` had 11 done exit claims,
  no pending payload/correction, 526 name-keyed delivered markers and 0 id-keyed markers; the old
  monitor had no running ids and there were no `die` events for `da_*` since its last tick.
  Container-id tracking therefore had no old ID it could announce. Foreign/old containers are
  never removed. (After the first new-build start the generic cross-project event-log seed added
  the three mock container IDs to dense's delivered set; none is a `da_*` ID and this does not
  change the replay count.)
- **Post-restart watch:** during the five minutes after the final observe start, no wake was sent:
  local stream `offset` stayed 53452, delivered entries stayed 200, pending and held stayed 0,
  and `lastDeliveryAt` stayed 1798612863215 (`2026-12-30T06:41:03.215Z`, mock seq 687).
  `wakey health` exited 0 and reported dense alive, mock retired, lab stream stable, pin
  `dense:live`, pending 0, held 0, undeliverable 0. Only dense keeps a route
  (`session-2f0fcde4-0b3f-4cbe-88b5-b9b8f6fc85b6`).
- **Profile rule text is still the old one.** `docs/self-service.md` has the final paste-ready
  block under the exact heading `` ## Paste-ready global rule text for `~/.dsh/rules/wakey.md` ``
  (it starts `**Session registration and project onboarding**`, uses `wakey up --project`, says
  the user chooses the container prefix, and says the first config comes from
  `wakey project init --observe`, not a template).
  The read-only `C:\Users\Minh\.dsh\rules\wakey.md` inspected during finalization was still the
  old v0.3.0 text with `wakey register`. Repo work must not edit the profile; the operator must
  paste the block when they choose to update the global rule.

## Source map

- `src/wakey/` has 36 Python modules: CLI, project schema/validation, self-service/up/family
  hot reload, queue/daemon/monitor/checkpoint, events/archives/state, pinning/registration,
  health/installer/remote/transport and MCP/journal.
- `plugin/wakey-bridge.js` owns stream, routing, delivery, held/pending handling and health;
  `plugin/health.js` evaluates health issues. `docs/self-service.md` is the operator/user
  contract and final rule-text block; `docs/self-service-live-test-plan.md` is the completed
  plan/result (its prompts are archived, not runnable instructions).
- Reliability regressions: `tests/test_wake_rules_e2e.py` drives real daemon and monitor code
  with fake Docker through the real plugin to fake sessions, and replays
  `tests/fixtures/lab-events-683-684.jsonl`; `tests/test_daemon.py` covers container identity,
  name reuse, restarts and foreign-container removal refusal; `tests/test_health.py`,
  `tests/test_project.py`, `plugin/test/bridge.test.mjs` and `plugin/test/health.test.mjs`
  cover routing/undeliverable/health. `tests/test_selfservice.py` covers `init --observe`,
  `up`, family hot reload, build display and the operator-widen guard.
- `docs/USAGE.md` is the full command/schema reference; `CHANGELOG.md` has the v0.4.0 and
  v0.4.1 release notes; `docs/known-issues.md` lists open limitations. `scripts/build_pyz.py` and
  `scripts/mock_scenarios.py` build the archive and deterministic CPU fixtures.

## Safety and operation

- Binding rules remain `AGENTS.md` plus the global rules: never write/delete on `C:\`, never
  permanently delete, lab writes only inside `/data/michael/wakeywakey/**`, and stop/remove only
  containers the daemon launched after checking prefix/owner/job labels. Never pin this
  WakeyWakey session for another project; a misrouted wake is report-only.
- Planned daemon stops do not wake. Only one daemon per project. No polling/sleep waiting for
  jobs outside an explicit bounded watch requested by the user.
- Test commands from repo root with `TEMP`/`TMP` under `D:\WakeyWakey\.tmp`:
  `.\.venv\Scripts\python.exe -m pytest -o addopts="" -q -ra`;
  `$env:PYTHONPATH='D:\WakeyWakey\src'; & 'D:\WakeyWakey-dev\.venv310\Scripts\python.exe' -m pytest -o addopts="" -q -ra`;
  `node --test plugin/test/*.mjs`. Never pass `--basetemp`.
- `.tmp/` and `wakey_report/` are untracked and were not committed. The live test and dense
  restart evidence is this handoff plus the plan, git tag and lab state; do not rerun either
  operation merely to regenerate it.
