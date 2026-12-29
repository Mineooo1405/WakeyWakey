# HANDOFF — v0.3.0 current state

Updated 2026-12-29 (Asia/Seoul). v0.3.0 finalization is complete; the live evidence and cleanup
record are in D-20261229-07.

## Release state

- **Local release:** version `0.3.0` in `pyproject.toml`, `src/wakey/__init__.py`, `uv.lock` and
  `plugin/package.json`. `README.md`, `CHANGELOG.md`, `docs/USAGE.md`,
  `docs/known-issues.md` and D-20261229-06 describe the tested scope.
- **Suite:** CPython 3.12.15 `686 passed, 2 skipped`; CPython 3.10.22 `686 passed, 2 skipped`;
  Node `130 pass, 0 fail, 0 skipped`.
- **Not in v0.3.0:** GPU jobs through `wakey submit` in live/owner mode; any alert while the DSH
  app is closed or the PC sleeps. Events wait and arrive late after reopen/resume. Adopted
  containers are not removed by WakeyWakey.
- **Live evidence before release finalization:** all mock rows passed — M00–M07 and M10–M15;
  M08/M09 were dropped. See USAGE §j and today's decisions D-01…D-05.
- **Final release check:** `smoke_final_030` (`mock-20261229-0401-2ee6`) exited 1 in 1.462 s;
  exactly one `container_exited` / `exception` event (seq 660) reached live session B at
  `2026-12-29T04:02:05.100Z`, with both streams saved before the daemon removed its container.
  Local and lab pyz match: size 199546, SHA-256
  `d2aedf6505a195667eae489a6be1b6c21641c4c09ace88b5bb52fd235fa1d929`.

## Lab and routing

- **Mock daemon:** `d20261229-124108-f079` was stopped, then the approved final smoke daemon
  `d20261229-130124-b5eb` ran and was also stopped by id. No mock daemon is running; do not start
  one by default.
- **DenseAnalysis:** retired 2026-12-28. Old heartbeat `d20261216-130126-70b8`, pid 12082 is
  stale; its route was removed and it remains on its pinned old pyz. Do not start or touch it.
- **Canonical routes:** none. The temporary `mock` route was removed after its final wake; Dense
  has no live route. `wakey pin --list` shows only its header.
- **Lab leftovers:** no `mock_*` container remains. The lab keeps `mock/mock_scenarios.py`,
  `state/projects/mock.json`, 22 mock queue rows with their log, 13 mock job log folders, and
  event seq 660. The final health snapshot after cleanup was:
  `OK plugin_age=0.8s daemon=dense:retired daemon=mock:retired stream=lab:stable,data_age=13.6s pin=none pending=0 held=0 oldest_pending_held=none last_delivery=2026-12-29T04:02:05.099Z,age=2m23s`.

## Source map

- `src/wakey/`: 28 modules (CLI, project schema/validation, queue, daemon, monitor, digest,
  events, pinning/registration, installer/remote).
- `plugin/`: DSH bridge and routing/health; `tests/` Python and `plugin/test/` Node.
- `scripts/build_pyz.py`, `scripts/mock_scenarios.py`, `scripts/m15_fake_stream_toast.mjs`.
- `docs/USAGE.md` command/schema reference and completed mock acceptance record; `CHANGELOG.md`
  changes since v0.2.0; `docs/known-issues.md` open limitations only.
- `dist/wakey.pyz`: rebuilt artifact; `wakey install --remote lab --upload-only` verifies and
  updates `/data/michael/wakeywakey/wakey.pyz`. Server processes pin their own hash-named copies.
- Lab mock files stay under `/data/michael/wakeywakey/mock/`; host `/tmp` is never a write target.

## Safety and operation

- Binding rules remain `AGENTS.md` (session pins, project registration, file safety, lab rules).
  All writes/scripts/temp files under `D:\`; no permanent deletes; lab writes only in the wakey dir;
  Docker/process actions require the recorded project, prefix, owner/job labels and approval.
- Never pin this WakeyWakey session for another project. A misrouted wake: report only its seq.
- Planned daemon stops do not wake. One daemon per project. No polling/sleep for jobs.
- Python 3.10 test environment for this release is `D:\WakeyWakey\.tmp\venv310-release`
  (CPython 3.10.22, pytest 9.2.0) because the older `.venv310` now points at 3.12.
- `.tmp/` and `wakey_report/` are untracked; do not commit them. Release commit/tag details and
  final lab inventory are in D-20261229-07.
