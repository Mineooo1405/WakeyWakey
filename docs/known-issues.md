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
