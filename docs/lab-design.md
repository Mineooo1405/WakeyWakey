# Lab phase design — wakey on the GPU server (proposal, not implemented)

Status: **proposal**. No product code, no GPU jobs, no lab config changes were made for this doc.
All lab facts below were collected read-only over `ssh -o BatchMode=yes -o ControlPath=none lab`
(host `163.180.160.201:7777`, user `michael`, key auth; the `# Password:` line in the config was
never read aloud, copied, or used).

## Measured baseline (items 1–3)

| Fact | Evidence |
|---|---|
| Lab user / home / storage | `whoami` → `michael` (uid 1006, groups `1006,999(docker)`); `HOME=/home/michael` (`drwxr-x---`); jobs go under `/data/michael` (`drwxr-xr-x michael root`), `/data` = 7.3 T, 2.7 T used, **4.7 T free** |
| Python | `python3 --version` → **3.10.12** (`/usr/bin/python3.10`); `python3 -m pip` → `No module named pip`; `python3 -m ensurepip` → `No module named ensurepip`; no `pip3`, no `uv`; a `venv` is creatable but pip-less |
| Docker | `docker ps` works **without sudo** (member of `docker`); `Docker version 29.7.2, build a7dcaa6`; 18 local images, incl. `python:latest` (Python 3.15.2, pip 26.2.2, `https://pypi.org` reachable → HTTP 200) and the `mci-vllm`/`mci-family` GPU images |
| Machine | `tmux 3.2a`; `nproc` 64; 188 GB RAM (184 GB available); 4× RTX 3090, 24576 MiB each, **all at 4 MiB / 0 % util** at investigation time (recorded before any job, per GPU rule 0) |
| SSH link | `ServerAliveInterval 60`, `ServerAliveCountMax 4` (≈240 s before the client gives up); connection setup 930 / 381 / 352 ms over 3 attempts |
| Survival probe (host) | `setsid nohup bash -c 'tick once per second'` pid `318410`: after the launching ssh session closed it showed `ppid 1`, own `sid`, and **103 ticks over ~100 s across two separate ssh sessions**, no gap |
| Survival probe (docker) | `docker run -d --name wakey-probe-ctr alpine:latest …` pid 318521 on the host, `Up About a minute`, 103 ticks; survived the same ssh disconnects |
| Cleanup | host process killed, container removed, `/data/michael/wakey-lab-probe` deleted; `host_proc_left=0`, `ctr_left=0`, `dir_left=no` |

Notes: no GPU job was run; the only writes were the two sleeper logs inside
`/data/michael/wakey-lab-probe` (removed). "Laptop app quit" was not literally performed (it would
end this session); the equivalent and stronger evidence is that the remote process needed **no live
local ssh client at all** — it was reparented to init in its own session and kept ticking, and a
client that dies without a pty cannot signal it. Direct app-quit test belongs to the test plan (§f).

## Decisions

### a. Event path lab → laptop: persistent stream, per-remote cursor

Plugin spawns, on Host start and after every reconnect:

```
ssh -o BatchMode=yes -o ControlPath=none lab wakey stream --after <cursor>
```

`wakey stream` (new subcommand on the lab side) tails `/data/michael/wakey-lab/state/events.jsonl`,
prints one JSON object per line for `seq > cursor`, flushes per line, and blocks. The plugin keeps
`wakey-plugin-state.json` → `{"remotes": {"lab": {"cursor": N}}}` and advances it only **after** the
delivery flush succeeds (same transactional rule as the local cursor, so delivery stays
at-least-once; the plugin dedupes by `(remote, seq)`).

- Reconnect: exponential backoff 1→2→4→8→16→30 s with jitter, reset after 60 s of clean streaming.
- Half-open detection: if no line arrives for 10 min, close and reconnect (writes may succeed on a
  dead TCP for a while).
- **Alternative considered:** periodic pull (`ssh lab wakey events --after N --limit 200` every 15 s).
  Simpler and sleep-proof, but adds 0–15 s latency and one ssh/batch per poll. **Chosen:** stream,
  because latency is the product; the pull stays as a degraded mode (3 stream failures in 5 min →
  poll every 60 s until a stream survives 10 min).
- Wake semantics are unchanged: idle → `agent-followup`; busy → `agent-steer`.

### b. Session routing: laptop-side `wakey remote run`

The laptop already has `DSH_SESSION_ID` in the env of every tool call. New wrapper:

```
wakey remote run lab --name loop7 -- python train.py
```

opens one ssh, records the session on the lab side, then launches there:

```
ssh lab wakey run --session session-32040110-… --name loop7 -- python train.py
```

Remote `wakey run` stamps `session` into `spec.json`/`meta.json` and every event (the local code
already writes it since the `lost`-wake fix). The laptop plugin routes by `session` exactly like
local events; unknown/empty session → pending (same as local case 9b). A job started by hand
(`ssh lab wakey run -- …`, no `--session`) is still visible but stays pending until a human runs
`wakey pending`.

Rejected alternative: a laptop-side routing table (remote job id → session). It duplicates state,
breaks when the user starts jobs by hand, and is unnecessary once the session travels in the event.

### c. Seq / cursor namespacing per remote

Each wakey home has its own monotonic `events.seq`: laptop `D:\WakeyWakey\.wakey`, lab
`/data/michael/wakey-lab`. Seq is therefore **per-remote**, not global; the plugin's cursor and
dedupe key are `(remote, seq)` and the event envelope gains `"remote": "lab"` (`"local"` for the
laptop, defaulted for old events). Consequences:

- One stream per remote, so no multiplexing or global ordering problem.
- Lab reinstall/wipe: `stream --after N` with `N > max(seq)` emits a control line
  `{"type":"cursor-reset"}` once and starts from 1; the plugin resets that remote's cursor and logs a
  warning (never silently re-delivers the whole history).
- Lab reboot does not reset seq (`/data` is persistent and backed up).

### d. Docker: `wakey watch --container`, launch with `docker run -d`

Two shapes, both keeping state on the host:

1. **Existing/launched containers** — `wakey watch --container NAME --name loop7` watches
   `docker events --filter container=NAME` (fallback: `docker inspect` every 2 s), and on exit
   publishes a wake whose digest comes from `docker logs --timestamps --tail 40 NAME` (bounded).
2. **Wrapper launch** — `wakey remote run lab --docker --image <img> --gpus '"device=0"' --name loop7 -- python train.py`
   translates to `docker run -d --name loop7 -v /data/michael:/data --gpus …` and then watches it.
   The container name and GPU index go into `meta.json`.

The wakey supervisor is **not** inside the container. Rejected: baking wakey into each GPU image
(the vllm/`mci-*` images pin Python versions and must not be rebuilt) or a mounted venv inside the
container (fragile `PYTHONPATH` coupling). Docker's daemon owns the container, so it survives the app
quitting and the ssh session vanishing — only `docker rm -f` or a daemon restart ends it.

### e. Reaper on lab and what `lost` means there

`wakey reap` on the lab side, run by `wakey stream`/`wakey mcp` start and by the plugin via one
`ssh lab wakey reap` per 5 min:

- **Host jobs**: `/proc/<pid>` gone **and** no `finished`/`error` event → `lost`; if alive but the
  heartbeat is older than 120 s → `alive-but-silent` (no `lost`). Linux pid-reuse is guarded by
  comparing `/proc/<pid>/stat` starttime (field 22) with the value recorded at spawn.
- **Container jobs**: `docker inspect` → `exited` with a code is a normal `finished` (published if it
  was missed); `dead`/absent while meta says running → `lost`; `restarting` counts as running.
- `lost` always means: **the worker is gone, no exit code was captured**. The digest becomes "last N
  lines of the log / `docker logs --tail 30`" plus the rerun hint (`--name` keeps the loop cap
  counting). There is no resume; unlike Windows, `lost` should be rare here, because jobs survive
  the laptop and only a lab reboot or `docker rm -f` can kill them.

### f. Test plan for the lab phase

Reuse the 9 laptop cases where the mechanism is shared (1 idle wake, 2 busy steer, 3 coalesce,
4 success silent, 5 simultaneous finish+message, 7 cap/`loop_key`, 8 two sessions, 9 redaction);
case 6 changes meaning: the job should now **survive** the app closing, and the wake arrives after
reopen from the cursor — that becomes its own test.

New cases, all CPU-only sleepers (no GPU work):

1. **Laptop asleep during job end** — start a 3-min job, suspend the laptop, wake it after the job
   finished: expect one wake within ~10 s of reconnect, correct cursor, no duplicate, digest intact.
2. **SSH drop mid-stream** — kill `ssh.exe` (or briefly drop the NIC) while a job finishes: expect
   backoff reconnect, exactly one delivery, cursor advanced once.
3. **App quit while a lab job runs** — quit the tray with a 5-min job running, reopen after it
   finished: expect the job still alive on the lab, wake delivered on reconnect, no `lost` event.
4. **Docker job** — `docker run -d` a 30 s failure: wake text carries the container's last log lines
   and exit code; a success is silent by default.
5. **Lab reboot / supervisor kill** — `kill -9` the supervisor (no sudo reboot): expect `lost` on the
   next reap, with the docker/log tail and the rerun hint.

Pass evidence per case: seqs, event→delivery and event→turn latency, duplicate count, pending count,
and for docker jobs the container name + image digest.

## Prerequisites / open questions

- **wakey must run on the lab host without root.** No pip, no ensurepip, no uv, and host installs are
  forbidden. Plan: bootstrap pip into `/data/michael/wakey-lab` with
  `python3 get-pip.py --prefix /data/…` (or `pip --target`), install the wheel built locally
  (`uv build` → `dist/wakey-*.whl`) into that prefix, and run with `PYTHONPATH=/data/michael/wakey-lab/site`
  — nothing touches `/usr`. Fallback: a small control container from `python:latest` (3.15, pip
  works) that runs wakey and talks to the docker socket.
- **`wakey stream` and `wakey remote` are new** (design only here); `wakey reap`/`wakey kill` exist
  locally and need a `/proc`-based pid path plus the docker-state path.
- **SSH keepalive is already sane** (60×4); no `ControlMaster` on this host, so streams are real
  connections — do not add one before measuring.
- **GPU policy**: only GPUs named in the user's item-0 answer may be used; jobs get
  `--gpus '"device=N"'`, unique `--name`, unique output dir; `nvidia-smi` is recorded before each
  run. The 4×3090 snapshot above is the pre-run baseline, not permission.
