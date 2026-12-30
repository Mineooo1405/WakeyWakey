# Known issues — open items only

As of v0.4.0, 2026-12-30. Fixed items are recorded in `CHANGELOG.md`, the relevant
`docs/decisions/YYYY-MM-DD.md`, and git history.

## Current limits

- **Operator widening was not live-tested, and GPU jobs through `wakey submit` are not
  available.** Observe-only self-service passed the 2026-12-30 live run. `project widen` has
  unit tests but was not exercised live. Config validation, plan approval and `--gpus` parsing
  exist, but the daemon supports only `observe`, `shadow` and `--mode smoke-only`. Smoke-only
  launches only CPU rows named `smoke_*` in family `smoke`; there is no live/owner GPU launch
  path, stop path or live GPU job wake. Do not present GPU submission as working.
- **No alert arrives while the DSH app is closed or the PC is asleep.** On the lab an event stays
  in the stream until a bridge resumes; held local rows stay on disk. Delivery can therefore be
  late. WakeyWakey cannot wake an agent or show a toast when neither the app bridge nor the
  Windows notification host is running. Reopen/resume the app, inspect health and the late event,
  and compare event time with received time. Server-side jobs are not killed by app closure or
  sleep.
- **A local supervised job does not outlive the DSH app.** Quitting the app can leave one `lost`
  wake for that job at next start. Use the lab queue for work that must survive the laptop.

## Open CLI tickets

1. **`wakey project validate --json` accepts the flag but does not emit JSON.** The validate branch
   prints its human summary and `project: OK`; `--json` is honoured only by `show`. Decide whether
   validate should emit a documented JSON report or reject the flag, keeping invalid-file exit
   codes stable.
2. **Validation errors still name the legacy `migration.*` / `cron_contains` fields.** New files use
   `external_watcher`, and saves write that name, but `project.normalize` errors still print
   `migration.mode`, `migration.status_file`, `migration.watcher_pattern`,
   `migration.watchers[i]…`, and bare `cron_contains`. Keep accepting the old keys, but report the
   canonical names consistently.
3. **`wakey policy P` does not distinguish a default from a saved override.** With no
   `projects/<name>.json`, it prints the effective fallback (`successes=wake max_hold_min=30.0`)
   and a file path as if that value were saved. After setting `--successes wake`, it still shows
   the irrelevant hold timeout. Mark defaults versus saved fields, or show only applicable fields,
   without changing wake-once semantics.

## Operational notes and agent-side pitfalls

- **PowerShell strips quotes inside a single `python -c` command.** Use a script file (or
  `--cmd-file` argv JSON for jobs) whenever the command contains quotes, backslashes, `$` or
  spaces. A visible `NameError` for a name defined in the inline snippet may be quote stripping,
  not a job bug.
- **Plugin lock files accumulate.** The bridge may rename a stale/released lock aside as
  `wakey-plugin.lock.*`; it never deletes files permanently. They are harmless and ignored by
  status/health reads, but there is no cleaner yet. Any future cleanup must send files to the
  Recycle Bin through `tools\recycle.ps1`.
- **Adopted containers are not cleaned up by WakeyWakey.** A row/container the agent started
  outside the daemon is archived, closed and reported on exit, but left in Docker so its logs can
  be inspected. Removing it is an explicit operator action after saving the needed logs. A
  daemon-launched container with failed log archiving is also retained.
