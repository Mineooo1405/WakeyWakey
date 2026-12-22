# AGENTS.md — mandatory safety rules for this repository

These rules apply to every agent, shell command, script, and test run that touches
this repository. They are not style advice.

## Session pins (learned 2026-12-21)

- When the user gives a session id, pin **exactly that id**. Never pin this
  WakeyWakey session (or `$env:DSH_SESSION_ID`) for another project.
- A wake that reaches this WakeyWakey session by mistake: report its seq and do
  nothing else. Do not deliver, redeliver, note, or act on it; wait for the user.

## Project-agent wake registration

These rules apply when this agent is working in another WakeyWakey-managed project
workspace (for example DenseAnalysis), not only in this repository.

- At the start of a session in a managed project, register your **own** session for
  exactly that project. The default is to run `wakey register --project <project>`
  in the agent's own shell: the CLI reads `$env:DSH_SESSION_ID` from that shell.
  The MCP fallback is `wakey_register(project="<project>", session=$env:DSH_SESSION_ID)`;
  `session` is a required argument because the MCP server may not inherit the
  shell's environment. Registration must come from the live session whose
  `DSH_SESSION_ID` and cwd match the project workspace. Never register a different
  session and never copy another session id from the user prompt.
- Registration is live-session based. Only the newest registered live session in
  the project workspace owns the project wakes; an older registration is retired.
  If a retired session is reopened, it must register again before acting.
- Every wake includes `to: <session id>`. Act only when that id is your own live
  session id and the registration still names you for the project. If a wake is
  addressed to another session, conflicts with your registration, or says
  `session_replaced`, do not handle it: report its seq and wait for the user.
- Do not hand-edit `.wakey/session.json` or the pin file to bypass a refused
  registration. A refusal means the plugin's live snapshot and workspace checks
  did not match; report the reason. `--force` is only for explicit user-directed
  pin overrides and never permits pinning the WakeyWakey session elsewhere.
- Project wakes remain owned by the current registration even while that session
  is offline: its events are held, not reassigned to another live session.
  Redelivery to an old session does not transfer ownership or release holds.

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
- A queue container writes only to the rw mounts declared in the project config; the wakey dir is
  never mounted.

### 6.2 Deleting on the server
- Never `rm`, `rmdir`, `find -delete`, `shred`, `truncate` on the server.
- To discard something wakey created, `mv` it into `<wakey dir>/.trash/<timestamp>/`. Only paths
  whose `realpath` is inside the wakey dir. The user empties `.trash` by hand.
- Queue rows and job dirs are never deleted; finished rows move to `state/archive/<yyyy-mm>/`.
  `.trash` moves of root-owned job outputs run through a labelled helper container, because the
  host user cannot move them. The helper may `mv` only a path inside the project's rw mounts
  (never a mount root, never the wakey dir) into `<project root>/.trash/<timestamp>/`, and nothing
  else; a destination outside `.trash` is refused.

### 6.3 Processes
- Only signal processes wakey started itself, and only after checking all three: the pid is in
  our job meta, the process owner is `michael`, and its start time matches the recorded one.
- Never `kill` by name, never `pkill`, `killall`, `kill -9 -1`, never touch another user's process.
- The queue signals nothing. Cancel and timeout are file flags (`CANCEL`, `STOP`) read by the
  daemon, which then stops only containers it launched, after checking the configured container
  prefix, the label `wakey.owner=michael` and the label `wakey.job=<job_id>`. Its log tail and
  exit code are stored first.

### 6.4 Docker
- Only containers wakey started: name prefix `wakey-michael-` and label `wakey.owner=michael`.
  Stop or remove a container only if both match.
- Never `docker system prune`, `docker image rm/prune`, `docker volume rm/prune`,
  `docker network rm`, never act on containers we did not start.
- Test containers: images already on the server only (no pulls of large images), no `--gpus`,
  limits `--cpus 1 --memory 512m`, no host volume mounts outside the wakey dir. Those limits are
  for test containers only.
- Real jobs launched by a project daemon are named `<project prefix><job>`, carry the labels
  `wakey.owner`, `wakey.project`, `wakey.job`, use `--gpus '"device=…"'` for the cards the daemon
  decided are free, `--cpus/--memory/--shm-size` only from the project config, `--pull=never`, no
  `--rm`, and exactly the declared mounts. A mount whose host contains the wakey dir is refused.

### 6.5 GPUs and load
- Tests never use a GPU. `nvidia-smi` read-only queries are allowed for digests.
- Test jobs: CPU only, at most 1 core each, at most 4 at once, each under 3 minutes.
- One ssh stream per laptop, reconnect backoff at least 1 s (cap 30 s). No new listening ports.
- `gpus.allowed` names the cards this project may use (`[0, 1, 2, 3]` for dense); a card is free
  only when it has no compute processes (anyone's) and at least `min_free_mib` free on two
  consecutive polls. Foreign processes make a card not free and are never touched. A multi-card job
  reserves the whole set. The queue never preempts, never falls back to another card, and never runs
  more than `gpus.max_concurrent` jobs. After a launch the daemon re-checks the card and reports
  `gpu_contended` once; it does not stop or move the job. GPU jobs need an approved plan (family +
  config hash + seeds + card-hours), recorded in the project file; a submit without one is refused.

### 6.6 Enforcement and audit
- Server-side code must enforce 6.1–6.5 itself (path `realpath` allowlist, pid owner + start-time
  check, docker label + prefix check, refuse to run as root), with a test for every refusal.
- Every action wakey takes on the server is appended to `<wakey dir>/audit.log`
  (time, laptop session id, action, target).
- Kill switch: if `<wakey dir>/STOP` exists, every wakey supervisor and stream on the server exits
  without touching jobs. `wakey uninstall --remote` creates it, then moves the dir into `.trash`.
- Before the first real use of any new remote command, show its exact server-side command and
  wait for the user's approval.
- The daemon enforces 6.1–6.5 itself, with a refusal test for each: a mount outside `data_root` or
  exposing the wakey dir, a GPU outside the allow-list, an image not on the server, a stop of a
  container whose labels do not match, a dispatch while a foreign watcher or the cron guard owns
  the queue, a GPU submit without an approved plan. Every launch appends one audit line (time,
  session, `action=launch`, job, container, image ID, GPU ids, command hash); cancel, timeout,
  stop and archive append their own.

### 6.7 Queue ownership
- Only one owner may dispatch for a project. The queue refuses to launch while
  `migration.watcher_pid_file` names a live watcher whose args match, and while
  `migration.cron_contains` appears in `crontab -l`. A second daemon is refused by the existing
  one-per-project guard. Cutover is recorded in `audit.log` (`action=queue-owner`).
