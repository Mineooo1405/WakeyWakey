# Known issues

## Open tickets, 2026-12-27 (reported only, not fixed in this change set)

Found while making the new-project guide and checking the `mock` setup. These are
deliberately left open: they are CLI/display cleanup, not part of the registration,
optional-watcher, CPU-only or wake-cap fixes.

1. **`wakey project validate --json` accepts the flag but never emits JSON.** The
   `validate` branch prints the human summary and `project: OK` exactly as without the flag;
   `args.json` is honoured only by `show`. This contradicts the command synopsis in
   `docs/USAGE.md`. Evidence: validating the CPU example with `--json` starts with
   `project file: …` and no JSON object. Decide whether validation should emit a documented
   JSON report or reject the unsupported flag; keep exit codes for invalid files stable.
2. **Validation errors still name the old `migration.*` / `cron_contains` fields.** A new
   file uses `external_watcher`, and saves write that name, but bad values are reported as
   `migration.mode`, `migration.status_file`, `migration.watcher_pattern`,
   `migration.watchers[i]…`, and bare `cron_contains` (from `project.normalize`). A user
   following the diagnostic may edit a key the saved file no longer contains. The legacy
   keys should remain accepted for compatibility; the ticket is only to report the canonical
   `external_watcher.*` name consistently in new errors.
3. **`wakey policy` does not distinguish an effective default from a saved override.**
   With no `projects/<name>.json`, `wakey policy P` prints
   `P: successes=hold max_hold_min=120` and the path, although no file was written; those are
   the plugin's fallback defaults (`policyDefaults()`), so the effective-policy value is
   right but the output looks like saved configuration. After setting only
   `--successes wake`, it still shows `max_hold_min=120` even though no hold timeout applies
   to immediate wakes. Mark defaults vs saved values (or show only applicable fields)
   without changing the defaults, the held-successes behaviour, or the wake-once-per-event
   semantics.

## Agent-side tool-input failure: PowerShell strips quotes inside `python -c`

Observed twice in the P1 probe (2026-12-09, desktop Host, Windows 11):

```
pwsh -Command python -c "raise FileNotFoundError(\"dataset_info.json\")"
```

PowerShell removes the inner double quotes before Python sees the command line, so Python
receives `raise FileNotFoundError(dataset_info.json)` and dies with
`NameError: name 'dataset_info' is not defined` instead of `FileNotFoundError` — and even the
outer quotes can mangle paths containing spaces. The failure then looks like a bug in the job,
not in the launch.

Rules for agents using this tool:

- Never build a Python program inline with `python -c` plus quotes. Write a `.py` file and run
  `uv run python path/to/script.py`. Same for `bash -c` / `docker run sh -c` layers.
- Prefer a script file whenever the payload contains quotes, backslashes, `$`, or spaces; the
  script file also becomes the log's source of truth for the digest's `command:` line.
- If a job reports `NameError` for a name that "is obviously defined", suspect launch-time quote
  stripping before editing the job.
- `python -c` calls from PowerShell with single quotes are only safe without nested quotes; do
  not rely on it.

The dogfood scenarios in `docs/dogfood.md` use script files for this reason.

## Fixed: prefixed secret names leaked into the digest (found 2026-12-09, Batch A case 9a)

A failing job printed `HF_TOKEN=â€¦`, `API_KEY=â€¦`, `DB_PASSWORD=correct-horse-battery-staple`.
The wake digest redacted the first two but delivered `DB_PASSWORD=correct-horse-battery-staple`
verbatim.

Root cause: `src/wakey/redact.py` matched secret keywords with a leading `\b`. There is no word
boundary between `_` and `P`, so any prefixed name (`DB_PASSWORD`, `MYSQL_PWD`, `PGPASSWORD`,
`MY_API_KEY`) escaped redaction while bare `PASSWORD=` was caught.

Fix (commit `704bbcc`): the keyword may carry a prefix â€”
`\b([A-Za-z0-9_.\-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth[_-]?token))\b`
â€” and the whole `NAME=value` (or `NAME: value`) is replaced. `tests/test_redact.py::test_prefixed_env_secret_names`
covers the prefixed forms and keeps ordinary prose (`the token budget: 100`) untouched.

Verification: the rerun job printed four fresh fake secrets; all four arrived as `NAME=<redacted>`.

Lesson: redaction tests must use the environment-variable spelling that real jobs print, not the
bare keyword. Add any new secret-name shape to that test before trusting the digest.

## Gap: wake cap keyed per job id did not stop a real rerun loop (fixed by `loop_key`)

`capPerHour` counted `job` ids, but every `wakey run` gets a fresh id, so "rerun the job each
time you are woken" never hit the cap (Batch A, 2026-12-09: two real reruns, `wakes[job]=1` each,
no cap). Fixed by carrying `loop_key` on every event (`--name`, else a hash of the normalized
command + cwd) and counting the cap per `loop_key`, plus a per-session backstop
(`sessionCapPerHour`, default 20). A repeated identical failure also adds
`same failure as the previous N run(s)` to the digest.

## Known issue: plugin lock files accumulate in the wakey home (`wakey-plugin.lock.*`)

Since deletion is Recycle-Bin-only (AGENTS.md), `plugin/wakey-bridge.js` never removes the
delivery lock. `acquireLockFile()` renames an existing `wakey-plugin.lock` aside when it looks
stale (holder dead, unparsable, or older than 60 s), and `releaseLockFile()` renames it aside on
every clean release:

- `wakey-plugin.lock.stale` - a lock judged stale (Windows falls back to
  `wakey-plugin.lock.stale-<pid>-<ms>` when the plain name already exists)
- `wakey-plugin.lock.released` / `.released-<pid>-<ms>` - normal release

So each Host start/quit leaves one or two small JSON side files next to the lock in the wakey
home (default `D:\WakeyWakey\.wakey\`, or the plugin's configured `home`). They are harmless:
`acquireLockFile()` only ever opens the exact `wakey-plugin.lock` name, `wakey doctor` ignores
them, and a rename collision just adds a unique suffix. Growth is roughly two ~60-byte files per
plugin load; an installation that restarts many times a day will collect them.

No fix yet (2026-12-09, user decision: note it, do not build a cleaner): a future `wakey gc-locks`
command should send names older than N days to the Recycle Bin via `tools\recycle.ps1`, never
delete them itself.

## Fixed 2026-12-21: `--help` mismatches (cleanup ticket, 2026-12-14)

Fixed offline, pending deployment: command groups have short help pages; `jobs` and `reap`
honour `--help` without acting; `journal note` exists; monitor/daemon/gpu help no longer
advertises invalid invocations; `project init` writes the canonical `external_watcher` key.
`docker` still has only `run` and `rm` (now stated by its help), and remote queue keeps its
action-before-host syntax (also stated in its help). Regression tests are in
`tests/test_cli_cleanup.py`, `tests/test_project.py` and `tests/test_checkpoint.py`.

Found while writing `docs/USAGE.md`; documented there as they behave today, not fixed. Each is
small and independent:

1. `wakey daemon --help`, `wakey docker --help`, `wakey hook --help`, `wakey playbook --help`
   print `unknown … action: --help` — a command group has no help page of its own.
2. `wakey reap --help` prints `wakey reap takes no arguments` instead of the reap description.
3. `wakey jobs --help` ignores the flag and lists jobs.
4. There is no `wakey journal note` on the CLI: notes exist only as the `wakey_note` MCP tool.
5. `wakey docker` has only `run` and `rm`; `status`/`logs`/`stop` do not exist (the monitor and
   the daemon cover inspection).
6. `wakey remote queue` takes the action before the host: `wakey remote queue list lab`.
7. `wakey remote monitor` shows `--name-regex` and `--target` as optional in `--help`, but
   starting a monitor requires both (only `--status`/`--finalize` work without them).
8. `wakey daemon run --rules` is accepted by argparse but refused at run time (rules come from
   the project config); the flag should not be advertised.
9. `wakey project set` accepts only `container.prefix`; any other key is refused.
10. `wakey submit --gpus` help says "all, none, or e.g. 2,3" while `none` duplicates
    `--cpu-only`.

## Fixed 2026-12-21: cleanup tickets from the 2026-12-15 freeze

Both are fixed offline, pending deployment. `tests/test_pyz.py` builds into its own
`tmp_path` (the build script accepts `--work`) and asserts that `dist/wakey.pyz` is unchanged.
`wakey doctor` probes remotes before printing its single summary; remote pyz warnings count
as warnings and remote probe failures count as failures. Tests are in `tests/test_pyz.py`
and `tests/test_install.py`.

1. `tests/test_pyz.py` rebuilds `dist/wakey.pyz` in place, so every `pytest` run changes the
   file and the next `wakey doctor` reports `remote lab: WARN server pyz differs from
   D:\WakeyWakey\dist\wakey.pyz`. Build the test archive into a temp dir instead and compare
   that, leaving `dist/wakey.pyz` untouched.
2. `wakey doctor` prints `remote lab: WARN server pyz differs …` but the summary line
   (`doctor: N failure(s), M warning(s)`) does not count it. Count remote pyz warnings (and
   other remote failures) in the summary, or label them as informational there.
