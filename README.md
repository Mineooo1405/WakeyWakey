# WakeyWakey

**Wake a coding agent when its long job finishes, fails or stalls.**

A coding agent that waits for a training run usually polls: it sleeps, reads the log, and sleeps again. Every check costs tokens and fills its context. With WakeyWakey the agent starts the job and ends its turn. When something happens, WakeyWakey starts the agent's next turn with a short summary: what happened, the exit code, and the log lines that matter.

It is built for the DeepSeek Harness (dsh) desktop app on Windows, with jobs running in Docker on a Linux server over SSH.

## How it works

```mermaid
flowchart LR
    A[Agent session] -- docker run --> C[Job container]
    D[Watcher on the server] -- reads state and logs --> C
    D -- events over SSH --> P[dsh plugin on the laptop]
    P -- wakes with a summary --> A
```

1. The agent starts a container whose name begins with the project's prefix, for example `demo_train_a`.
2. A small watcher on the server follows every container with that prefix.
3. When something happens, the dsh plugin wakes the session registered for the project.
4. The agent checks the result, writes a note, and starts the next job.

The watcher only watches. It does not choose GPUs, start your jobs, or stop or delete containers you started.

## What wakes the agent

| Event | When |
|---|---|
| Finished | The job ends with exit code 0 |
| Failed | The job crashes, runs out of memory, cannot start, or prints a known error line. The wake names the cause when it can, such as a missing file or a CUDA error |
| Stalled | The GPU is idle and the log is silent for 30 minutes, or a CPU job stops logging for 40 minutes |
| Progress check | Once, at a chosen point of a long run. Off unless you turn it on |
| No jobs left (optional rule) | Every job of the project has ended |
| Server problem | The disk is almost full (less than 50 GB free) |

By default a clean success and a failure each wake the agent; clean successes are not held. A wake normally arrives within about 25 seconds, and each is delivered once to one session.

In a new project all of these are on, except Progress check and No jobs left. `wakey up` prints the rules in use.

## Install

You need Windows with dsh and [uv](https://docs.astral.sh/uv/). The server needs Docker, Python 3.10 or newer, and an SSH key login. The examples call the server `lab`, a host name from your SSH config.

```powershell
uv sync
wakey install                 # dsh plugin and MCP tools; backs up the profile files it changes
wakey install --remote lab    # the server part
```

Restart dsh, then check:

```powershell
wakey doctor
wakey health
```

If `wakey` is not on your PATH, use `.venv\Scripts\wakey.exe`.

## Use it in a project

The agent runs these commands itself, in its own dsh shell, from the project folder.

**1. Create the config, once per project.** Choose a prefix of at least 3 characters that ends in `_`.

```powershell
wakey project init --observe --project demo --container-prefix demo_ --remote lab --repo .
```

**2. Start watching, in every new session.**

```powershell
wakey up --project demo
```

Continue when it prints `coverage ready`. This command starts the watcher if none is running and registers the session for the wakes. In a new session it takes over from the old one, even while a job runs. It also prints the enabled rules, and warns if neither `stall` nor `log_silent` is enabled.

**3. Describe each kind of job.**

```powershell
wakey family add --project demo --match train_ --steps 1000 --expect-min 180 --progress-at 0.1
```

This covers containers named `demo_train_*`: 1000 steps, about 180 minutes, one progress check at 10%. For a new family, leave out `--progress-at` for short jobs, because every wake costs tokens. Omitting it when updating an existing family leaves that family's progress setting unchanged.

**4. Start the job and end the turn.** The agent starts its container with `docker run -d --name demo_train_a ...`. Do not use `--rm`. For progress checks, the job prints lines like this:

```text
WAKEY step=100 total=1000 loss=0.42
```

**5. On a wake,** the agent checks the result, calls `wakey_note` once, and starts the next job.

## Other uses

```powershell
wakey run --name train --expect 'ckpt/*.pt' -- python train.py    # a job on this PC
wakey remote run lab --cmd-file run.json --name train             # one job on the server
wakey jobs                                                        # list jobs
```

## When a wake does not come

Run `wakey health`. It prints `OK`, `STARTING`, or `PROBLEM` with the reason. If the watcher or the connection stays broken for about 10 minutes, Windows shows a notification.

| You see | Do this |
|---|---|
| `wakey up` refuses | Read the reason it prints, and report it. Some steps may already be done; running it again is safe. |
| `build: outdated` | The watcher runs a different build from this laptop. `wakey up` reuses it and never restarts it automatically. The operator can restart it when no job is running |
| Nothing arrived overnight | If dsh was closed or the PC was asleep, no wake could be delivered. Server events wait and arrive when dsh is open again |

## Limits

- **dsh must be open to receive a wake.** Server jobs keep running without it. Jobs started on the PC stop when dsh closes.
- **WakeyWakey does not start GPU jobs.** The agent starts them.
- **`wakey project widen` has not been tested on a real server.** It is needed only for `wakey submit`, a job queue that the steps above do not use.
- **It relies on internal dsh functions.** A dsh update can break it, so run `wakey doctor` and one short job after each update.

## Safety on a shared server

- The watcher follows only containers matching the project's container prefix or its configured legacy patterns.
- A run is identified by its Docker container ID, so reusing a name is safe.
- WakeyWakey removes only containers it started itself. A container that ran is removed only after its logs are saved; a failed launch can be cleaned up without logs.
- **Only the operator widens rights.** `wakey project widen` is for an ordinary PowerShell outside an agent session. It refuses when `DSH_SESSION_ID` is set.

## Status

**v0.4.1 — released 30 December 2026.** It adds stall, log-silence, early-error and low-disk wakes for new observe-only projects. The v0.4.0 live test used CPU jobs and two agent sessions. A progress check, a failure and a completion each arrived exactly once, and the completion went to the session that had taken over. See the [test record](docs/self-service-live-test-plan.md).

## Documentation

| Document | Contents |
|---|---|
| [docs/self-service.md](docs/self-service.md) | Project setup in full, and the rules to give your agents |
| [docs/USAGE.md](docs/USAGE.md) | All commands, settings and troubleshooting |
| [docs/known-issues.md](docs/known-issues.md) | Open problems |
| [docs/HANDOFF.md](docs/HANDOFF.md) | Current state, for whoever maintains this next |
| [CHANGELOG.md](CHANGELOG.md) | Changes in each version |
| [AGENTS.md](AGENTS.md) | Safety rules for agents working on this repo |

## Development

```powershell
python -m pytest           # Python 3.10 and 3.12
node --test plugin/test/
```
