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
wakey run --name train --expect 'ckpt/epoch=9*' -- python train.py   # digest checks the output
wakey remote run lab --cmd-file run.json                     # job on the lab, survives app quit
wakey remote watch lab --container wakey-michael-eval        # watch a running container
wakey jobs                                                   # list, digests
```

`--expect` takes a glob (repeatable) resolved against the job's cwd, and the digest reports each
pattern as present (a sample path and size) or `MISSING`. An exit-0 job that skipped its last step
therefore no longer reads as a clean success; the check is read-only (directory entries and
`stat`, no file contents) and capped at 200 matches and 1 s per pattern. `watch --pid` accepts it
too, `remote run` forwards it, and `watch --container` refuses it because those paths live inside
the container.

`--cmd-file` takes a JSON list of argv (`["python","train.py"]`) or one argv per line; prefer it
for anything involving quotes, `$` or spaces, because a shell can split it differently
(`docs/known-issues.md`). Every event carries the launching session, so the wake goes to the
session that started the job.

## Project monitor (read-only)

```
wakey monitor --name-regex '^da_' --exclude ejpark_cl --empty-min 10 --stall-min 30 \
    --rules rules.json --target da_orchestrator --project dense
```

One monitor per project, recorded in meta like a job (so it is ours), STOP-file aware and
audit-logged. It reads only `docker ps` names first, then `docker inspect`/`docker logs` for the
matching containers and `nvidia-smi` utilization for their GPUs; it never prints anything about
another user's container. Rules are on/off, fire once per episode with re-arm, and are capped per
hour: `queue_empty`, `stall`, `log_silent`, `watcher_dead`, `eta_exceeded`, `early_error`,
`disk_low`, `oom_killed`, `restarting`, `container_exited`, `results_ready`. The rules file lives at
`<wakey dir>/state/rules/<project>.json` and is uploaded by `wakey remote monitor`; defaults are in
`docs/copilot-delivery.md` (`container_exited` is the only rule on by default in a rules file).

## Project daemon (phase 3a: shadow only)

```
wakey daemon run --project dense --shadow      # decides, records, launches nothing
wakey daemon status --project dense            # heartbeat age per project
wakey remote daemon lab --project dense --shadow --dry-run   # exact server argv
```

The daemon replaces the per-project monitor: one process per project, the same rules and the same
event stream, plus dispatch decisions. **Its rules come from the project file alone** —
`container` (match pattern), `monitor` (poll, exclusions, cap), `migration` (status table, job-log
glob, watcher pid/heartbeat/drained/queue-log paths) and `rules` (rule parameters); `--rules` is
refused, so a hand-kept rules file cannot drift from the config that launches jobs. Only one rules
engine per project: a daemon refuses to start while a monitor of the project is alive, and a monitor
refuses while the daemon runs. Its first tick
reconciles: jobs whose status row ended after the previous monitor/daemon heartbeat are reported
once as `container_exited`, and a restart never repeats one. In shadow mode it writes only decisions to
`<wakey dir>/queue/<project>/queue.log` (`would_launch job=… gpus=… reason=…`,
`would_wait job=… reason=gpu_busy|preflight|plan|deps|max_concurrent|shadow`), and only when a job's
decision changes, plus one hourly `summary` line; the file rotates at 20 MB into `archive/`. The
launch path is
absent from the code, not hidden behind a flag. It reads the watcher's plan file read-only and
mirrors only the jobs still pending there as `shadow` rows (a job that leaves the plan is archived),
adopts running `da_*`
containers as `running`, and writes a heartbeat each tick. Every stream keepalive carries that
heartbeat; the plugin wakes `daemon_dead` once per daemon incarnation after three missed polls.

## Delivering to a non-dsh agent

A dsh session can be named directly: `--target session:<session-id>`, or by workspace with
`--target workspace:<path>` (the plugin delivers to the newest live session whose cwd is that
path, and holds the event until one opens). Events can also target a non-dsh consumer:
`--target <consumer>` on the monitor, then
`wakey mcp --remote lab --consumer <consumer>` as a stdio MCP server (serves `wait_for_event`,
`list_jobs`, `job_digest` with a per-consumer cursor) and `wakey hook stop --wait 50 --remote lab
--consumer <consumer>` as a Copilot Stop hook. The dsh plugin ignores events whose target is not a
dsh session. Configuration examples, the rule list and the measured Copilot tool-call limit are in
`docs/copilot-delivery.md`.


## Journal

Every wake leaves a record even when the turn is busy. The plugin appends the wake (seq, rule,
label) to `.wakey/journal/<job>.md` and one line per wake to `.wakey/journal/INDEX.md`; the woken
turn adds the substance - result, decision, next step - with the `wakey_note` MCP tool that the wake
prompt asks for. A real note replaces the automatic entry for the same wake, so a job has one entry
per wake; a turn that ends without a note is recorded as `auto`, and a turn with no reply as `none`.
A coalesced wake that receives one note copies it to the other jobs it covered.

`wakey journal <job>` prints a job's entries, `wakey journal --index` the index. Notes are redacted,
capped (4 KB for a note, 2 KB for an automatic entry) and rotated at 256 KB per job with three
generations kept. The journal lives on the laptop (`$WAKEY_HOME/journal/`), never on the lab.


## Playbooks (optional)

A playbook is a file you write at `.wakey/playbooks/<project>.json`; for the failure labels you
choose, the plugin puts your instructions in front of the digest instead of the digest alone, and
stops after `max_attempts` with an escalation message. Playbooks match the digest's failure label
(`oom`, `shape_mismatch`, …), never the rule name, so an unlisted label stays report-only. Smoke
runs (`smoke_*`) are always report-only, and one job gets at most `max_total_attempts_per_job`
playbook wakes across all labels — a success event is the only reset. Nothing is generated from job
output, and no playbook exists until you write one: format, labels, attempt counting and
`wakey playbook validate|dry-run` are in `docs/playbooks.md`. Nightly numbers live in
`docs/dogfood-log/YYYY-MM-DD.md`.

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
