# wakey

Wake a coding agent when a long job ends, fails or stalls — and hand it a short digest instead of
a long log, so the agent never has to `sleep` + `tail` again. `wakey` runs a job under a detached
supervisor, classifies the exit (success, OOM, import error, timeout, …), redacts secrets, and
delivers one wake to the agent session: `agent-followup` when the agent is idle, `agent-steer`
when it is busy. The same mechanism works for jobs on a GPU server over SSH, where the job
survives the app closing. Measured end-to-end in `docs/self-wake-results-2026-12-09.md` (laptop)
and `docs/lab-results-2026-12-10.md` (lab).

A real delivered digest (lab job, 120 s failure):

```
wakey job j20261210-030543-cee1 (l1)
status: failed  exit: 1  duration: 120.2s  label: unknown_failure
hint: no known pattern matched: read the tail and add a rule if this repeats
cmd: sh -c sleep 120; exit 1
```

## Install

```
wakey install                 # local: dsh plugin + MCP row, writes profile files (backed up)
wakey install --remote lab    # optional: also upload the server pieces to a host in ~/.ssh/config
wakey doctor                  # checks python, temp, state, plugin, MCP row, and remote health
```

`wakey install --dry-run` prints the diff and touches nothing; plain `wakey install` applies it
and copies each touched profile file to `.backups/<timestamp>/` first. After installing, restart
the dsh app so the plugin loads. Python 3.10+; the runtime is the standard library only; Windows
and Linux.

## Daily use

```
wakey run --name train -- python train.py                    # local, detached supervisor
wakey remote run lab --cmd-file run.json                     # job on the lab, survives app quit
wakey remote watch lab --container wakey-michael-eval        # watch a running container
wakey jobs                                                   # list, digests
```

`--cmd-file` takes a JSON list of argv (`["python","train.py"]`) or one argv per line; prefer it
for anything involving quotes, `$` or spaces, because a shell can split it differently
(`docs/known-issues.md`). Every event carries the launching session, so the wake goes to the
session that started the job.

## Safety on a shared server

`wakey` is built to be boring on a machine other people use: it writes only inside its own
directory, never uses sudo, never installs packages, launches only containers it names
`wakey-michael-*` with the matching label, signals only pids it recorded, and accepts no
recursive delete of its own. The full binding rules are in **AGENTS.md section 6** (lab server);
they apply to every line of server-side code.

## Windows note

Local jobs do **not** outlive the app: a tray → Quit kills the processes spawned from its shell
tool, and you get one `lost` wake on the next start (digest + rerun hint) instead of a silent
loss. Lab jobs are unaffected — they are owned by the server, and the wake arrives on reconnect
(case L11 in the lab results). Do not close the app mid-job if the job runs locally and must
finish.

## Uninstall

```
wakey uninstall               # local
wakey uninstall --remote lab  # also stops server streams and quarantines the server files
```

Local uninstall removes the plugin/MCP row and bundle entry (backing up the files it changes);
server uninstall creates `STOP`, stops the streams, and moves `wakey.pyz` and `state/` into
`.trash/<timestamp>/`.

Tests: `uv run pytest`, `node --test plugin/test/`. See `docs/decisions/` for the design record.
