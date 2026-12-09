# Known issues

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
