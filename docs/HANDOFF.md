# HANDOFF — v0.3.0 current state

Updated 2026-12-29 (Asia/Seoul). The final live release check is in progress; this page and
`docs/decisions/2026-12-29.md` are updated with its evidence when it finishes.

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

## Lab and routing

- **Mock daemon:** `d20261229-124108-f079`, mode `smoke-only`, poll 10 s, target
  `workspace:D:\workspace\wakey-mock`; it was running at the start of finalization. Only this
  project may be used for the release check; stop it afterwards. Do not start one by default.
- **DenseAnalysis:** retired 2026-12-28. Old heartbeat `d20261216-130126-70b8`, pid 12082 is
  stale; its route was removed and it remains on its pinned old pyz. Do not start or touch it.
- **Canonical route:** `registrations.json`; currently `mock` is registered to its live B session.
  Dense has no live route. Treat the ID printed by `wakey pin --list` as authoritative.
- **Final release action:** build from the release commit, upload-only (mock only), verify local =
  lab sha256, stop the running mock daemon by id, start one fresh smoke-only daemon at poll 10,
  submit `smoke_final_030` exception on CPU, confirm exactly one `container_exited` / `exception`
  wake delivered to B with saved stdout/stderr, then stop the new daemon, remove the mock route,
  and remove only exited `mock_*` containers after logs are saved. Keep mock config and scripts.
  Tag and push only if the live check passes.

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
  final lab inventory are in D-20261229-07 once the live check completes.
