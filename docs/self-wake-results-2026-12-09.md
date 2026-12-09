# Self-wake results — 2026-12-09

End-to-end results for `wakey` waking the agent that launched the job (no subagent watching, no
polling). Everything below was measured on this laptop with the production path: `wakey run`
(CLI, detached supervisor) + the `wakey-dsh` Host plugin (`agent-followup` when idle,
`agent-steer` when busy) + `wakey mcp` (wake tool + reaper). Timestamps are wall clock (Asia/Seoul)
or UTC as stated.

Harness: DeepSeek Harness 0.2.2-rc.5, profile `desktop`, plugin `@mineooo/dsh-plugin-wakey` 0.2.0.
Test suite: 69 pytest + 17 node.

## Final status per case

| # | Scenario | Expected | Result |
|---|---|---|---|
| 1 | Self-wake, idle agent, 2 min | one wake, prompt turn | **pass** — 120 s failure (`seq1`): event 03:32:56Z → followup 03:33:01.684Z (+5.7 s) → turn 03:33:04.686Z (+8.7 s); 600 s success: event 03:43:11 → followup 03:43:16.827Z → turn 03:43:16.9 (+5.8/+6 s) |
| 2 | Same, agent busy in a 90 s tool | `agent-steer`, no lost wake | **pass (2nd attempt)** — `j…130532-f779` failed at 30.9 s, steer `04:06:09.006Z` landed while blocked 04:05:33→04:07:05, delivered once, digest intact |
| 3 | Several finishes within 5 s | one wake per batch | **pass** — 4 jobs launched 03:45:37.677Z, events `seq8–11` at 12:45:39/40/41/41 (2 s spread), one followup `03:45:45.312Z` with all four |
| 4 | Success silent by default / silent when disabled | no wake for success; failure still wakes | **pass** — `wakeOnSuccess: false`: success `seq12` 13:33:34 recorded, no wake; control `seq13` failed 120.6 s, steer `04:35:36.279Z` |
| 5 | Finish + user message at the same moment | message and wake both delivered | **pass** — `case5c` wake steered `04:27:35.115Z` while the user's "ping c5" was processed in the same window; both landed once |
| 6 | App closed during the job | wake on reopen | **pass** — `case6d` reaped at boot (`seq18`, 05:18:54Z), steer `05:18:59.989Z` (+6.0 s) to this session; startup line said `wakeOnSuccess=true` |
| 7 | Wake cap | 3 wakes, then cap note, then silence | **pass** — synthetic `#1001/#1002` 03:48:28.599Z, `#1003` 03:48:36.671Z, `#1004` 03:48:44.726Z, cap note `#1005` 03:49:07.853Z, `#1006` silent, 15 min quiet; real `case7`: 04:15:56.378Z, 04:16:17.529Z, 04:16:26.634Z, cap note 04:16:35.725Z, silent afterwards |
| 8 | Two sessions, one state dir | wake to the right session only | **pass** — second chat `session-34d6e6b8-…`: job `j…132043-90f1` `seq7`, followup 04:20:55.238Z to that session, none to the first; control 04:22:04.861Z to the first |
| 9 | Redaction in the wake text | no secrets in digest | **pass after fix** — `DB_PASSWORD` leaked in run 1; after the prefix-aware pattern: `DB_PASSWORD`, `MYSQL_PWD`, `MY_API_KEY`, `GITHUB_TOKEN`, `PGPASSWORD` all `<redacted>`; unknown session `9b` kept pending, no wake; `9c` plugin opens no network listener |

## Bugs found and fixed

1. **Secret leak in the digest (`DB_PASSWORD`).** `src/wakey/redact.py` used `\b` before the key,
   which never matches after `_` in `DB_PASSWORD`. Pattern is now
   `(?i)\b([A-Za-z0-9_.\-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth[_-]?token))\b(\s*[=:]\s*)(\"?)([^\s\"',;]+)`
   → `\1\2\3<redacted>`; `the token budget: 100` stays untouched. Test:
   `test_prefixed_env_secret_names`.
2. **Per-job wake cap never fired for a retried failure.** The cap was keyed by job id, so each rerun
   (new id) started a fresh budget. Jobs now carry a `loop_key` (explicit `--name`, else
   `sha1(cmd + cwd)`), events and digests repeat it, and the plugin caps per `loop_key` with
   `same failure as the previous N run(s)` in the text. Synthetic + real loops both capped.
3. **`lost` wakes were never delivered.** Supervisors did not record `session` in `meta.json`, so the
   reaper published `session: ""` (`case6b`, boot 13:49:36) and nothing was routed. Fixed by writing
   `session` into the meta for spawn and watch jobs and by falling back to `spec.json` in the reaper;
   verified end to end (fake stale job → `seq16` delivered as a steer 05:04:03.489Z).
4. **Reaper timing hole.** A 120 s heartbeat rule skipped a job whose app had been reopened quickly
   (heartbeat only ~30 s old) and then never looked again. Now: **dead supervisor pid *and* dead
   worker pid ⇒ reap immediately**, heartbeat age only when some pid is alive (pid-reuse guard);
   `wakey mcp` reaps at start **and every 60 s** on a daemon thread. Covered by three new tests.
5. **Race on `meta.json` (WinError 5).** Heartbeat writes collided with readers opening the file;
   `write_json` now retries `os.replace` for up to 2 s and heartbeat write errors are swallowed.
6. **Spurious "state lock busy" line.** The plugin's own poller raced its own flush; the flusher now
   returns early when a flush is already in flight (`_flushing` guard).
7. **Cap-notification path read the wrong batch field.** The cap note parsed `notes.split(" ")[3]`,
   which always yielded `"for"`, so the capped flag was never set; notes are now objects
   (`{job, text}`) and `_ack` marks the job.

## Windows behaviour (measured, and the reason the design looks like this)

- A normal **tray → Quit** of the Host cleans up every process spawned from its shell tool. Three
  probes (plain `python.exe`, a renamed copy `pywprobe.exe`, and a `cmd.exe` loop) all stopped
  ticking at the same second as the quit. `DETACHED_PROCESS`, `CREATE_BREAKAWAY_FROM_JOB` (accepted,
  no winerror 5), WMI `Win32_Process.Create` and `schtasks` did **not** keep anything alive.
- Therefore: **jobs do not outlive the app.** `wakey run` is right for jobs that finish while the app
  is open; for "close the app and come back", the supervisor dies and the reaper publishes one
  `lost` wake on the next Host start (`label: supervisor_lost`, digest + hint to rerun with
  `--name`). The worker is gone; it is not resumed.
- Case 6's final evidence: reaped 0.1 s after plugin start, delivered 6.0 s after the event, i.e.
  inside the ~10 s pass bar, with `wakeOnSuccess=true` already active.
- Earlier confounder worth remembering: closing via Task Manager "End task" on the app group kills a
  *different* set of processes than tray Quit; only tray Quit is the supported comparison.

## Open items for the lab phase

- **Long jobs outliving the app** (hours): needs a supervisor outside the app — a per-user scheduled
  task at logon, a Windows service, or simply run the job on the GPU server over SSH where the app
  lifecycle is irrelevant. Today the honest behaviour is "lost on quit".
- **Reaper only runs while `wakey mcp` is mounted.** If the MCP row is removed/disabled, nothing
  reaps. Optional hardening: have the plugin spawn `wakey reap` on start as well.
- **`lost` digest shows only the last log line** (the live tail may be dozens of lines); extend the
  digest to the last few lines for lost jobs.
- **Cap state is per plugin process** (reset on restart) and session-cap is 20/h; acceptable locally,
  revisit with long-running lab agents.
- **Pid-reuse guard is heartbeat-only.** A recycled pid with a fresh heartbeat delays a lost wake up
  to 120 s; a supervisor generation token would remove even that window.
- **GPU box**: `ssh lab` (163.180.160.201:7777, user `michael`, 4× RTX 3090, docker 29.7.2, Python
  3.10.12) is reachable with the laptop key, but the design here never used it; remote jobs and a
  remote reaper are the natural next step.
- **Headless fallback** (`dsh --profile headless --session-id …`) exists but is not installed; it
  fails fast with `SessionAlreadyOwnedError` while the desktop owns the session, so it stays a
  fallback for "app closed and the job kept running off-box".
