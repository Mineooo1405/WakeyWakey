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

## 6. Lab server (shared machine: other people's data, jobs and GPUs)

The lab server is shared. A mistake there hurts labmates, not only us. These rules apply to
every command sent over ssh and to every line of server-side wakey code.

### 6.1 Where wakey may write
- Only inside the wakey dir chosen at install (`/data/michael/wakeywakey/**`) and `/tmp/wakey-michael-*`.
- Never write to another user's home or data dir, `/data` itself, `/etc`, `/opt`, `/usr`, shared
  dataset or model folders, or our own `~/.bashrc`, `~/.profile`, `~/.ssh`, crontab, systemd units.
- No `sudo`, no package installs (`apt`, system `pip`, `conda` base), no changes to docker or
  ssh configuration on the server.

### 6.2 Deleting on the server
- Never `rm`, `rmdir`, `find -delete`, `shred`, `truncate` on the server.
- To discard something wakey created, `mv` it into `<wakey dir>/.trash/<timestamp>/`. Only paths
  whose `realpath` is inside the wakey dir. The user empties `.trash` by hand.

### 6.3 Processes
- Only signal processes wakey started itself, and only after checking all three: the pid is in
  our job meta, the process owner is `michael`, and its start time matches the recorded one.
- Never `kill` by name, never `pkill`, `killall`, `kill -9 -1`, never touch another user's process.

### 6.4 Docker
- Only containers wakey started: name prefix `wakey-michael-` and label `wakey.owner=michael`.
  Stop or remove a container only if both match.
- Never `docker system prune`, `docker image rm/prune`, `docker volume rm/prune`,
  `docker network rm`, never act on containers we did not start.
- Test containers: images already on the server only (no pulls of large images), no `--gpus`,
  limits `--cpus 1 --memory 512m`, no host volume mounts outside the wakey dir.

### 6.5 GPUs and load
- Tests never use a GPU. `nvidia-smi` read-only queries are allowed for digests.
- Test jobs: CPU only, at most 1 core each, at most 4 at once, each under 3 minutes.
- One ssh stream per laptop, reconnect backoff at least 1 s (cap 30 s). No new listening ports.

### 6.6 Enforcement and audit
- Server-side code must enforce 6.1–6.4 itself (path `realpath` allowlist, pid owner + start-time
  check, docker label + prefix check, refuse to run as root), with a test for every refusal.
- Every action wakey takes on the server is appended to `<wakey dir>/audit.log`
  (time, laptop session id, action, target).
- Kill switch: if `<wakey dir>/STOP` exists, every wakey supervisor and stream on the server exits
  without touching jobs. `wakey uninstall --remote` creates it, then moves the dir into `.trash`.
- Before the first real use of any new remote command, show its exact server-side command and
  wait for the user's approval.

