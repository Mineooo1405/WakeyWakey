# HANDOFF — current state for a new session

Verified read-only on 2026-12-21 12:15 local (Asia/Seoul). Details live in the linked files;
this page only says where things stand.

**Offline changes after the deployed state below (not deployed):** redelivery no longer
releases held successes; live-workspace self-registration (`wakey_register` /
`wakey register --project`) and recipient lines in wakes; pin/live-session guard and killed/
oom_killed labels (already committed in `e16e380`/`ba12bcf`); canonical `external_watcher`
and `progress_check`/`progress_check_at` with old keys read; standard `WAKEY step=...` line;
`wakey journal note`; command help/project-init/doctor summary tickets; pyz tests no longer
rebuild `dist`; mock-project report-only plan in [mock-project-plan.md](mock-project-plan.md).
Latest offline addition (not deployed): `wakey health`, persisted plugin health telemetry,
local Windows notifications for >10 min stale daemon/stream or wakes pending on an offline
pin (one per episode plus recovery), real-delivery timestamps and held-release `held#seq`
log labels — see [decisions/2026-12-22.md](decisions/2026-12-22.md). `wakey health` reads
the old plugin state as `PROBLEM ... no health telemetry` until the app restarts with the
updated plugin; the restart is still frozen.
The app restart and DenseAnalysis-dependent deployment are still frozen.

## Deployed state

- **Lab daemon**: `d20261216-130126-70b8`, pid 12082, mode `shadow` (decisions only, no
  launches), poll 60 s, target `workspace:D:\workspace\DenseAnalysis`, started
  2026-12-16T04:01:27Z. Check: `wakey remote daemon lab --status`.
- **Server code**: `/data/michael/wakeywakey/wakey-60f06e9e06b1.pyz` (the pinned copy the daemon
  runs), sha256 `60F06E9E06B10C8E74BE4EDBB20BCB4E44B162C278F5D9362DE0B1671F42D08D`;
  `/data/michael/wakeywakey/wakey.pyz` is the same (doctor `pyz sha 60f06e9e06b1`).
- **Lab project config**: `/data/michael/wakeywakey/state/projects/dense.json`, sha256
  `C00C3DF07EF9C21CFA5D53612FEC87CD4623A430EC2ACA0105DD416C71AC4CE8` = local
  `.tmp/dense-project-v11.json` (v11). No v-next local draft exists.
- **Laptop**: `main` at `7aaf53e`, pushed, clean tree. Plugin instance `861dd2f7` pid 10748,
  started 2026-12-18T07:27:02Z. `wakey doctor`: 0 failures, 0 warnings, remote lab OK,
  orphans 2.
- **Pins**: `D:\WakeyWakey\.wakey\session-pins.json` =
  `{"dense": "session-26298995-c71c-4f35-9c7a-78dc6517715a"}`, sha256
  `48A6056D169166D71DADBAFE0017688FCC130EB97BCE9FAC0E3DAB87ACBCB7A2`. Pins are read fresh at
  each routing decision (`_loadPins` in the bridge), so no app restart is needed for a pin change.
- **Wake policy**: `.wakey/projects/dense.json` =
  `{"wake_policy": {"successes": "hold", "max_hold_min": 30.0}}`. Clean successes are held,
  released once on drain, failure, or after 30 min. The file is re-read from disk.
- **Stream**: cursor `.wakey/remote-cursors.json` = `{"lab": 499}`; server `events.jsonl` has
  499 lines, last #499 2026-12-21T02:32:28Z (`container_exited condq423d_smoke`, completed,
  held).

## What works, what is shadow / planned

The status table in [README.md](../README.md) is authoritative; one line each:

- **Working**: local supervisor/digest/redaction/classification, `--expect`, remote
  install/run/watch/stream plus server guard and audit, project monitor rules, daemon
  restart-gap reconcile, smoke-only dispatch (3 smokes 2026-12-14 05:05–05:09Z), mid-job
  checkpoint rule (tested, no live wake yet), journal/MCP tools/playbooks, delivery to a non-dsh
  agent (measured — `docs/copilot-delivery-results.md`).
- **Shadow**: the daemon currently runs `shadow` (decisions logged, nothing launched) and
  replaces the smoke-only daemon since 2026-12-14 16:34Z. GPU job launches by the daemon are
  **planned**, not implemented (no live path; plan gate only in `project validate`).
- **By design**: a local job does not outlive the app (one `lost` wake on next start).
- **Not active**: mid-job progress checks wake only in shadow. The pyz test rebuild ticket is
  fixed offline: tests build under their `tmp_path` and leave `dist/wakey.pyz` untouched.

## Open tickets and pending decisions

- [known-issues.md](known-issues.md): (1) PowerShell strips quotes in `python -c` — agent-side,
  write script files; (2) plugin lock files accumulate (`wakey-plugin.lock.*`) — harmless, no
  cleaner yet (`wakey gc-locks` later via `tools\recycle.ps1`). The `--help`, journal-note,
  pyz-test-rebuild and doctor-summary tickets are fixed offline (pending deployment).
- Decisions: [2026-12-14](decisions/2026-12-14.md) (plan-order shadow rows, `wakey_note` for
  remote jobs, phase 3b smoke-only dispatch + mount validation, family `es750c`, row status
  `unknown`, restart-gap reconcile/cursor), [2026-12-15](decisions/2026-12-15.md) (14 misrouted
  wakes → pin + sticky routing, freeze restart, wake policy hold). There is no
  `docs/decisions/2026-12-16.md`; the 12-16 work (wake text for job-less wakes, deploy
  60f06e9e) is in the repo history and this page.
- Pending: daemon `live` mode (GPU dispatch, plan gate) is still planned. The global
  `~/.dsh/AGENTS.md` describes the lab daemon as "smoke-only"; the deployed daemon is `shadow`
  — the two should be reconciled in wording. Shadow is the mode that observes all `da_*`
  containers; smoke-only is only selected with `--mode smoke-only`.
- The 3b shadow comparison needs the watcher's next real launches to pair against
  `would_launch` lines (`docs/queue-design.md` §3a).

## Rules enforced (do not relax without the user)

- **AGENTS.md sections 0–6** ([../AGENTS.md](../AGENTS.md)): everything on `D:\`; temp under
  `D:\WakeyWakey\.tmp` (dot-source `tools\env.ps1` before python/uv/pytest); never
  `--basetemp`; deleting = Recycle Bin only via `tools\recycle.ps1`; never delete permanently;
  echo resolved absolute paths before writes/moves; `C:\` (incl. `C:\Users\Minh`, `%TEMP%`) is
  read-only (only `$DSH_HOME/AGENTS.md` when the user asks); the lab is shared — wakey writes
  only `/data/michael/wakeywakey/**` and `/tmp/wakey-michael-*`, `.trash` instead of rm,
  processes only by recorded pid + owner + start time, docker only `wakey-michael-*` with the
  owner label, tests CPU-only under 3 min, GPUs only the allowed list, audit every action,
  STOP kill switch, and **show the exact new server command and wait for approval before first
  use** (§6.6).
- **Report before deploy**: show the plan / diff / exact server command, wait for approval
  before upload, restart, a push, or a change to a reported number. A wake never authorises a
  launch, stop, restart or deletion.
- **Deploy procedure**: commit → `scripts/build_pyz.py` (server guard on) →
  `wakey install --remote lab --upload-only` (sha256 verified, old pyz to `.trash`, no smoke) →
  stop the daemon by its job-scoped STOP (`wakey remote daemon lab --stop <id>`), wait until
  its status is `stopped` → start `wakey remote daemon lab --project dense --shadow` → check
  status, first status line, and that no `queue_empty` (or other) wake fires on start.
  Planned restarts do not wake. One daemon per project (a second is refused).
- **Freeze / exception practice**: while the user keeps the DenseAnalysis queue frozen, only
  the main queue watcher with default paths runs (`da_*` containers, no `--rm`, no
  `RUNLOG_OVERRIDE`, no second watcher); smokes only as `da_smoke_*` in the foreground; any
  other run needs the user's approval and is recorded in the decision file with the reason.
  Mistaken or unapproved actions are reported and logged, never hidden.
- **App restart**: only for plugin code changes; check `wakey doctor` after the restart
  (0/0, load line newer than the plugin file). Pin changes and policy edits need no restart.
- **On a wake**: act on the digest first; routine success wakes get `wakey_note` and the reply
  `wakey#<done>/<total>` only; failures go to `wakey_report/YYYY-MM-DD.md` and the decision
  log. Playbooks only for the three approved labels, max 2 attempts per job+label.

## Where things live and the commands used most

- **Repo**: `src/wakey/*.py` (28 modules), `plugin/` (`index.js`, `wakey-bridge.js`,
  `journal.js`, `remotes.js`), `tests/`, `scripts/build_pyz.py`, `tools/env.ps1` +
  `tools/recycle.ps1`, `dist/wakey.pyz`. Docs: `docs/USAGE.md` (command reference, MCP tools,
  AGENTS templates), `docs/queue-design.md` (schema, daemon, monitor rules), `docs/known-issues.md`,
  `docs/decisions/YYYY-MM-DD.md`.
- **Laptop state** `D:\WakeyWakey\.wakey\`: `events.jsonl`, `wakey-plugin.log`,
  `wakey-plugin-state.json` (pending, held, routes), `session-pins.json`,
  `projects/<project>.json` (wake_policy), `remote-cursors.json`, `journal/` (`INDEX.md`,
  `_project-dense.md`, per-job `.md`), `playbooks/dense.json`.
- **Lab** `/data/michael/wakeywakey/`: `wakey.pyz`, `wakey-<sha12>.pyz` (pinned copies),
  `.trash/`, `audit.log`, `state/events.jsonl`, `state/projects/dense.json`,
  `state/daemons/dense.episodes.json` + `dense.json`, `state/queue/dense/queue.log`,
  `state/jobs/<id>/`, `state/logs/`. Queue inputs:
  `/data/michael/runlogs/{queue_status.tsv, watcher.plan, watcher.pid, watcher_heartbeat,
  watcher.drained, queue.log, jobs/<job>.log}`. Project: `/data/michael/DenseAnalysis`.
- **Commands** (start with
  `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; . D:\WakeyWakey\tools\env.ps1`):

```
.\.venv\Scripts\wakey.exe doctor
.\.venv\Scripts\wakey.exe remote daemon lab --status
.\.venv\Scripts\wakey.exe remote daemon lab --stop <id>
.\.venv\Scripts\wakey.exe remote daemon lab --project dense --shadow
.\.venv\Scripts\wakey.exe install --remote lab --upload-only
.\.venv\Scripts\wakey.exe pin dense <session-id>        # pin --list / pin --remove
.\.venv\Scripts\wakey.exe held dense ; wakey policy dense --max-hold-min 30
.\.venv\Scripts\wakey.exe health
.\.venv\Scripts\wakey.exe journal --tail 20 ; wakey jobs
.\.venv\Scripts\wakey.exe project show dense
.\.venv\Scripts\python.exe scripts\build_pyz.py
pytest -q ; node --test plugin/test/
```

  Read-only ssh from PowerShell: `ssh -o BatchMode=yes -o ControlPath=none lab "..."`.
