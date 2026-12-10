# Lab phase results — 2026-12-10

End-to-end results for wakey against the GPU server `lab` (Ubuntu, Python 3.10.12, docker
29.7.2, `/data/michael/wakeywakey`). Status: **closed**. Batch L-A ran on 2026-12-10 from a
single dsh session; L11 ran the same day with the user closing and reopening the desktop app.

Harness: DeepSeek Harness `0.2.2-rc.5`, profile `desktop`, plugin `@mineooo/dsh-plugin-wakey`
0.2.0. Code: branch `lab`, commits `cdc5d90` → `05a8a45` → `85cac13` → `b425d25`. Suites at
release: **148 passed / 1 skipped on Python 3.12.15 and 3.10.22**, node **34/34**.

## How the measurements were taken

- Every job was launched from the agent session with `wakey remote run lab --test …` (L1–L10
  with an inline argv, as the `--cmd-file` path was added later; L11 and later with `--cmd-file
  <json>`) or through the guarded container path (L12), not by hand on the server.
- The server writes `events.jsonl`; one plugin stream per remote (`ssh lab wakey stream --after
  <cursor>`) delivers events and advances `remote-cursors.json` only after delivery.
- `server event ts` = `events.jsonl` timestamp (UTC); `delivery ts` = the plugin's `followup:` /
  `steer:` log line (UTC, laptop clock). Laptop↔lab clock skew measured with `date -u` on both
  sides is **≤ ~2 s**, so latencies are quoted to one decimal and read as ±2 s.
- L11's "server event ts" is the finalize timestamp of the job's `finished` event
  (`03:50:05Z`, from the server-side `audit.log`/`meta.json`); its delivery is the post-reopen
  followup at `03:54:50Z`.

## Results per case (L1–L12)

The L-numbers follow the laptop Batch A case numbers; L10–L12 are lab-only. Cases marked
"not re-run" were already measured on the laptop where the transport is identical; Batch L-A
deliberately covered only the modes where the remote path differs.

| Case | Scenario | Result | Server event ts (seq) | Delivery ts | Notes |
|---|---|---|---|---|---|
| L1 | Idle wake, 2 min failure | **pass** | 03:07:44 (#2) | 03:07:47.312 | 120.2 s job; one wake, digest, event→turn 3.3 s |
| L2 | Busy agent, `agent-steer` | not re-run (laptop case 2 pass) | — | — | same digest/bridge path; steer while a tool blocks was measured 2026-12-09 |
| L3 | 4 finishes within ~3 s | **pass** | 03:08:04–03:08:07 (#3–#6) | 03:08:08.499 | one wake with `#3 #4 #5 #6`; 5 s coalesce held; cursor 6 |
| L4 | Success silent / `wakeOnSuccess` | not re-run (laptop case 4 pass) | — | — | remote path uses the same `wakeOnSuccess` gate |
| L5 | Finish + user message together | not re-run (laptop case 5 pass) | — | — | same bridge queue |
| L6 | App closed during a local job (`lost`) | not re-run (laptop case 6 pass) | — | — | on the lab this becomes L11: the job survives, so no `lost` |
| L7 | Loop cap | **pass** | 03:08:36 #7, 03:08:45 #8, 03:08:56 #9, 03:09:06 #10 (cap note), 03:09:22 #11 | 03:08:39.694, 03:08:49.752, 03:08:59.844, 03:09:10.936 | 3 wakes, one "wake cap reached for l7: 3 wakes in the last hour", then silence: #11 advanced the cursor with **no** followup and no wake in 45 s |
| L7-control | 2 min success, different name | **pass** | 03:12:12 (#12) | 03:12:15.837 | proves the silence above was the cap, not a dead stream |
| L8 | Two sessions, one state dir | not re-run (laptop case 8 pass) | — | — | remote events carry `session`; routing code is shared |
| L9 | Redaction | **pass** | 03:12:23 (#13) | 03:12:26.970 | `HF_TOKEN`, `OPENAI_API_KEY`, `DB_PASSWORD` all arrived as `<redacted>` in `cmd`, `error` and `tail`; none of the fake values appeared |
| L10 | SSH drop mid-stream | **pass** | 03:14:39 (#14) | 03:14:42.277 | killed only the plugin's ssh child (pid 33360); log `stream exited (code 4294967295) after 4441 s; reconnect 1 in 807ms`; one delivery, cursor 13→14 once |
| L11 | App quit while a lab job runs | **pass** | 03:50:05 (#21, job 240.3 s) | 03:54:50 | app closed across the finish; job completed on the server (`failed`, exit 1, finalize 03:50:05Z); reopen 03:54:44Z, stream `--after 20` at 03:54:47Z took the lease 03:54:48Z, old stream gone, exactly one wake (#21), cursor 21 |
| L12 | Docker container job | **pass after 3 attempts** | 03:19:32 (#18) | 03:19:35.512 | container `wakey-michael-l12`, `--pull=never`, `ncpus=1e9`, `mem=536870912`, no device requests, label `wakey.owner=michael`; exit 5; wake `failed exit: 5`, `cmd: <container> wakey-michael-l12`; removed via guarded `docker rm` |

Sequence numbers are the server's monotonic `events.seq`. L11's event is seq 21 (the job's
finish, created while the app was closed); delivery on reopen was one message carrying that
digest, not a replay of the earlier events.

## Defects found and fixed during the lab phase

1. **`remote run` dropped `--test`** — a lab test job could bypass the 4-job cap. Forwarded,
   commit `cdc5d90`.
2. **`remote watch --container` passed `--interval`, which the server `watch` parser never had**
   — the watch died in argparse before recording anything (first L12 attempt left a dropped
   event #17). Removed, commit `05a8a45`.
3. **Container watch did not forward `--session`** — the resulting event had an empty session and
   the plugin (correctly) dropped it, so a finished container job produced no wake. Forwarded,
   commit `05a8a45`.
4. **`docker rm` required the full prefixed name** while `docker run` accepted the short one —
   cleanup after L12 was refused. `remove()` now prefixes like `launch()`, commit `05a8a45`.
5. **PowerShell split the ssh argv, mangling the container command** (`sh -c sleep 60` instead of
   `sh -c 'sleep 60; exit 5'`). Fixed by quoting and, permanently, by `--cmd-file` + `shlex.join`
   for every agent-side launch, commit `85cac13`.
6. **Duplicate streams after a remotes.json rewrite.** The installer rewrote `remotes.json`; the
   plugin's record watcher restarted the stream at the same moment the reconnect logic did, so
   two ssh children and two server streams ran, and a server stream did not exit when its ssh
   died. Duplicate deliveries were possible (`#18` was delivered once). Fixed by the lease
   (server side) plus "spawn only when no live child" (plugin), commit `85cac13`; L11 verified
   one stream and no leaked process across a real app quit.
7. **Server streams were not killable within §6.3** (no meta pid; see below). Replaced by the
   lease, which makes them exit by themselves, commit `85cac13`.
8. **A stream kept running on BrokenPipe/EOF** — it now exits on a dead stdout, commit `85cac13`.
9. **Doctor gaps** — no orphan count, no local-vs-server pyz hash comparison, no restart warning;
   and the warning first covered only `index.js`. All fixed, commits `85cac13` / `b425d25`.
10. **GPU line in every digest** — now only for `oom`/`cuda_error` or when
    `CUDA_VISIBLE_DEVICES` is set, commit `85cac13`.
11. **S4b server-safety defects** (found before Batch L-A, fixed in `30844bb`): shell lines to the
    server did not start with `umask 077;`, an existing `STOP` was not cleared on install, the
    pyz did not default to server guard on, the concurrency cap was not limited to test jobs,
    and stream audit lines said `session=unknown` instead of the laptop hostname.

## The §6.3 deviation and the lease fix

During Batch L-A, two orphaned server streams (`457874`, `458034`) were terminated with
`kill -TERM`. The check was owner (`ps -o user=` → `michael`) and argv
(`/data/michael/wakeywakey/wakey.pyz stream`), plus the pids came from our own `ps` listing — but
**§6.3 also requires the pid to be in our job meta, and stream processes are not in the job
meta.** That is a real deviation and it is recorded here rather than glossed over. `457874` had
already exited; `458034` was killed. `wakey` no longer needs this class of action.

The replacement is the **stream lease**: on `stream` start the process writes
`state/streams/<client-host>.lease` (`pid`, process start time, `taken_at`). Every keepalive it
checks the lease; if the lease is no longer its own, it exits cleanly and writes a
`stream-stop ... taken by another stream` audit line. A new stream for the same client host takes
the lease, so at most one stream per laptop is live, old ones leave within one keepalive, and no
server-side signal is ever needed. L11 is the evidence: the pre-quit stream (`472658`) exited on
its own when the app closed (no eviction line at reopen), the reopened stream took the lease at
`03:54:48Z`, and no orphan remained.

## The 240 s L11 exception

AGENTS.md §6.5 limits test jobs to under 3 minutes. The L11 job deliberately ran 240 s
(`sh -c 'sleep 240; exit 1'`). It was **requested by the user's prompt** (a 4-minute job is the
only way to close the app mid-job), was idle CPU only, was the only job running, and used no GPU.
It is disclosed here so the exception is not silently normalized.

## Not verified in this phase

- L2, L4, L5, L6, L8 were not re-run on the lab; their laptop Batch A results stand.
- Laptop-asleep and lab-reboot / `docker`-lost-container paths (lab design §f, cases 1 and 5)
  were not exercised.
- The docker launcher is **test-only**: 1 CPU, 512 MiB, no `--gpus`, mounts only under the wakey
  dir. A real GPU eval needs a deliberate change to that policy (see the real-use plan).
- Windows behaviour is unchanged: local jobs stop when the app quits and produce a `lost` wake.
  Only lab jobs survive the app.
