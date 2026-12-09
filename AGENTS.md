# AGENTS.md — mandatory safety rules for this repository

These rules apply to every agent, shell command, script, and test run that touches
this repository. They are not style advice.

## Why these rules exist

On 2026-12-09, between ~14:37 and ~14:42, most of `C:\Users\Minh` was deleted while a
lab-phase agent session was running in `D:\WakeyWakey`. Locked files survived
(`NTUSER.DAT`, parts of `AppData`); everything else was removed and later restored
from backup. The repository's own code was audited and has **no delete path outside
its own directories**. The most plausible cause is a shell command run by that
session, most likely `pytest --basetemp=<path>` where `<path>` resolved to the home
folder — pytest recursively deletes the given basetemp before every run. This is
unproven, so the rules below remove the whole class of accident rather than one
command.

## 0. Where scripts are created and run

- Create every script, log, venv, build output and temp file **on `D:\`**, inside
  this repository (`D:\WakeyWakey\...`) or another folder under `D:\` that the user
  named. Nothing new is written to `C:\`.
- Run every script and test with the working directory under `D:\`.
- Before running Python, pytest, uv or any script, point temp files at the repo:
  `$env:TEMP = 'D:\WakeyWakey\.tmp'; $env:TMP = 'D:\WakeyWakey\.tmp'`
  (create the folder if missing). `.tmp/` is git-ignored.
- Before a command that writes or removes files, print the resolved absolute working
  directory and target paths.

## 1. pytest

- **Never pass `--basetemp`** — not on the command line, not in `addopts` in
  `pyproject.toml`, not through an environment variable, not in a script or doc
  example. Use pytest's default per-session temp directory.
- Do not set `PYTEST_DEBUG_TEMPROOT` to anything outside the OS temp directory.
- `tests/conftest.py` enforces both points: it aborts the session if `--basetemp`
  is supplied, if the session temp base resolves outside `tempfile.gettempdir()`,
  or if any test's `WAKEY_HOME` resolves outside that test's `tmp_path`. A
  violation aborts the whole session.
- Run tests from the repository root (`uv run pytest`), never against a path that
  is not checked into this repo.

## 2. Deleting = Recycle Bin only

- **Never delete permanently.** Forbidden: `Remove-Item`, `del`, `erase`, `rd /s`,
  `rmdir`, `rm -rf`, `shutil.rmtree`, `os.remove`, `os.unlink`, `Path.unlink`,
  `fs.rm*`/`fs.unlink*`, `git clean`, emptying the Recycle Bin.
- **To delete a file or folder, send it to the Recycle Bin** with the repo script, and
  only with it:
  `powershell -NoProfile -File D:\WakeyWakey\tools\recycle.ps1 -Path "<absolute path>"`
- The path must be absolute, under `D:\`, existing, and not `D:\`, the repo root or
  `.git`. The script refuses anything else. Do not work around a refusal: stop and
  ask the user.
- If Windows says the item is too large for the Recycle Bin, stop and ask the user.
  Do not delete it another way.
- In code (tools, tests), call `tools\recycle.ps1` instead of a delete API, or leave
  the item in `D:\WakeyWakey\.tmp\`.
- Only two permanent deletes are tolerated, both on regenerated content inside the
  repo: pytest cleaning its own numbered temp dirs under `D:\WakeyWakey\.tmp`, and
  `scripts/build_pyz.py` replacing `build/pyz`. Nothing else.

## 3. Computed paths in destructive operations

- Never put a path into a delete or move when that path is unset, empty, computed
  from the environment, or derived from user/model input.
- First **echo the resolved absolute path**, check that it starts with
  `D:\WakeyWakey\`, and only then act on it. If the check is not obvious, stop and
  ask the user.

## 4. `C:\` and `C:\Users\Minh`

- **Read-only.** Never create, modify, move, or delete anything on `C:\`, including
  `C:\Users\Minh`, `%TEMP%`, `%APPDATA%` and `~`. Temp files go to
  `D:\WakeyWakey\.tmp` (section 0).
- Do not `cd` into the home directory, do not write logs or build outputs there,
  and do not "tidy" it.
- Profile files under `C:\Users\Minh\.dsh\` may be **read** for diagnostics; any
  write to them requires explicit user approval for the exact file and change.

## 5. Before running any destructive command

1. Echo the resolved absolute path(s) involved.
2. Verify each is inside the allowed root (`D:\WakeyWakey`).
   Deletion goes through `tools\recycle.ps1` (section 2).
3. Run the command. If either check fails or is ambiguous, stop and ask.
