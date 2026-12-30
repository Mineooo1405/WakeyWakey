"""wakey command line."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from wakey import (__version__, digest as digest_mod, guard, installer, mcp_server, pinning,
                   reap, state, stream as stream_mod, supervisor, wake_policy)
from wakey.util import pid_state, read_json, write_json


def _one_line(text: str, limit: int = 400) -> str:
    return " ".join(str(text).split())[:limit]


def plan_audit_path() -> Path:
    return state.home() / "audit.log"


def _audit_plan_approval(family: str, digest: str, text: str, session: str) -> None:
    """Append the approval to the laptop audit log, with the session that ran it."""
    path = plan_audit_path()
    line = (f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} session={session} "
            f"action=plan-approve target=family={family} sha256={digest} "
            f"text={_one_line(text)!r}\n")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError as err:  # never lose the approval because the log is unwritable
        print(f"project: could not append to {path}: {err}", file=sys.stderr)


def _split_dash(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" in argv:
        index = argv.index("--")
        return argv[:index], argv[index + 1:]
    return argv, []


def cmd_run(argv: list[str]) -> int:
    options, command = _split_dash(argv)
    parser = argparse.ArgumentParser(prog="wakey run", add_help=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--stall-min", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=0.0, help="seconds; 0 disables")
    parser.add_argument("--test", action="store_true",
                        help="mark as a test job (server-side concurrency cap)")
    parser.add_argument("--session", default=None,
                        help="harness session id (default: $DSH_SESSION_ID)")
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--cmd-file", default=None,
                        help="file with the server command (JSON list or one argv per line)")
    parser.add_argument("--expect", action="append", default=[], metavar="GLOB",
                        help="file or glob the job must produce; the digest checks it")
    args = parser.parse_args(options)
    if args.cmd_file:
        if command:
            parser.error("use either --cmd-file or a command after --, not both")
        from wakey import remote as remote_mod

        try:
            command = remote_mod.read_cmd_file(args.cmd_file)
        except (OSError, remote_mod.RemoteError) as err:
            parser.error(str(err))
    if not command:
        parser.error("missing command after --")
    reap.reap_all()
    info = supervisor.start_job(command, name=args.name, stall_min=args.stall_min,
                                timeout_s=args.timeout, session=args.session, cwd=args.cwd,
                                test=args.test, expect=args.expect)
    print(f"job: {info['job_id']}")
    if args.name:
        print(f"  name: {args.name}")
    print(f"  log: {info['log']}")
    print("  events: wakey mcp -> wait_for_event")
    return 0


def cmd_watch(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey watch")
    parser.add_argument("--pid", type=int, default=None)
    parser.add_argument("--log", default=None)
    parser.add_argument("--container", default=None)
    parser.add_argument("--name", default="")
    parser.add_argument("--stall-min", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=0.0)
    parser.add_argument("--session", default=None)
    parser.add_argument("--cmd-file", default=None,
                        help="file with watch argv (JSON list or one argv per line)")
    parser.add_argument("--expect", action="append", default=[], metavar="GLOB",
                        help="host file or glob the watched job must produce")
    args = parser.parse_args(argv)
    if args.cmd_file:
        from wakey import remote as remote_mod

        try:
            extra = remote_mod.read_cmd_file(args.cmd_file)
        except (OSError, remote_mod.RemoteError) as err:
            parser.error(str(err))
        # The file is the complete server-side argv; parse it as such.
        return cmd_watch(extra)
    if args.container:
        if args.expect:
            parser.error("--expect cannot check paths inside a container; "
                         "declare the glob on the host that runs the job")
        directory = supervisor.make_container_job(args.container, name=args.name,
                                                  stall_min=args.stall_min,
                                                  timeout_s=args.timeout,
                                                  session=args.session)
        code = supervisor.supervise_container(directory)
        print(digest_mod.render_digest(digest_mod.build_digest(directory)))
        return code
    if args.pid is None or not args.log:
        parser.error("watch needs --pid and --log, or --container NAME")
    directory = supervisor.start_watch(args.pid, args.log, name=args.name,
                                       stall_min=args.stall_min, timeout_s=args.timeout,
                                       session=args.session, expect=args.expect)
    code = supervisor.supervise(directory)
    print(digest_mod.render_digest(digest_mod.build_digest(directory)))
    return code


def cmd_stream(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey stream")
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll", type=float, default=1.0)
    parser.add_argument("--keepalive", type=float, default=15.0)
    parser.add_argument("--path", default=None)
    parser.add_argument("--client-host", default="",
                        help="laptop hostname for the audit line")
    args = parser.parse_args(argv)
    return 0 if stream_mod.follow(args.after, once=args.once, poll=args.poll,
                                  keepalive=args.keepalive, path=args.path,
                                  client_host=args.client_host) >= 0 else 1


def cmd_mcp(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey mcp")
    parser.add_argument("--remote", metavar="HOST", default=None,
                        help="serve monitor events from this remote's stream over ssh")
    parser.add_argument("--consumer", default=None,
                        help="consumer name for the remote cursor (default: mcp)")
    args = parser.parse_args(argv)
    if args.remote:
        return mcp_server.serve(remote=args.remote, consumer=args.consumer or "mcp")
    return mcp_server.serve()


def cmd_daemon(argv: list[str]) -> int:
    usage = ("usage: wakey daemon run --project P [--shadow | --mode smoke-only|observe] | "
             "wakey daemon status")
    if argv and argv[0] in ("-h", "--help", "help"):
        print(usage)
        print("  run     run the project daemon (shadow, observe, or approved smoke-only)")
        print("  status  show recent daemon heartbeats")
        return 0
    if not argv:
        print(usage, file=sys.stderr)
        return 2
    action, rest = argv[0], argv[1:]
    from wakey import daemon as daemon_mod

    if action == "run":
        parser = argparse.ArgumentParser(prog="wakey daemon run")
        parser.add_argument("--project", required=True)
        parser.add_argument("--shadow", action="store_true",
                            help="decide and record only; never launch (phase 3a)")
        parser.add_argument("--mode", default="", choices=list(daemon_mod.MODES),
                            help="shadow (default), observe (long-lived read-only), or smoke-only (launch family smoke)")
        parser.add_argument("--poll", type=float, default=None)
        parser.add_argument("--id", default="", help="daemon id (assigned by the launcher)")
        parser.add_argument("--rules", default="",
                            help=argparse.SUPPRESS)
        parser.add_argument("--once", action="store_true", help="run one tick and print it")
        args = parser.parse_args(rest)
        mode = args.mode or ("shadow" if args.shadow else "")
        if not mode:
            print("daemon: pass --shadow, or --mode smoke-only or --mode observe",
                  file=sys.stderr)
            return 3
        try:
            return daemon_mod.run(args.project, shadow=(mode == "shadow"), mode=mode,
                                  poll=args.poll,
                                  rules_path=args.rules, once=args.once,
                                  daemon_id=args.id)
        except daemon_mod.DaemonError as err:
            print(f"daemon: {err}", file=sys.stderr)
            return 1
    if action == "status":
        parser = argparse.ArgumentParser(prog="wakey daemon status")
        parser.add_argument("--project", default="")
        parser.add_argument("--json", action="store_true",
                            help="machine-readable heartbeat rows (self-service readiness)")
        args = parser.parse_args(rest)
        print(daemon_mod.status_json(args.project) if args.json else daemon_mod.status(args.project))
        return 0
    print(f"unknown daemon action: {action}", file=sys.stderr)
    return 2


def cmd_daemon_status(argv: list[str]) -> int:
    return cmd_daemon(["status", *argv])


def cmd_monitor(argv: list[str]) -> int:
    if argv and argv[0] == "--finalize":
        parser = argparse.ArgumentParser(prog="wakey monitor")
        parser.add_argument("--finalize", required=True, metavar="ID",
                            help="mark a monitor's stale meta stopped (process already gone)")
        parser.add_argument("--reason", default="stale meta")
        args = parser.parse_args(argv)
        from wakey import monitor

        try:
            meta = monitor.finalize(args.finalize, reason=args.reason)
        except monitor.MonitorError as err:
            print(f"monitor: {err}", file=sys.stderr)
            return 3
        print(f"monitor {args.finalize} status={meta.get('status')} "
              f"ended_at={meta.get('ended_at')}")
        return 0
    parser = argparse.ArgumentParser(prog="wakey monitor")
    parser.add_argument("--id", required=True, help="monitor job id (assigned by the laptop side)")
    parser.add_argument("--name-regex", required=True)
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--empty-min", type=float, default=10.0)
    parser.add_argument("--stall-min", type=float, default=30.0)
    parser.add_argument("--poll", type=float, default=60.0)
    parser.add_argument("--target", required=True)
    parser.add_argument("--project", default="")
    parser.add_argument("--rules", default="",
                        help="rules JSON file (state/rules/<project>.json)")
    args = parser.parse_args(argv)
    from wakey import monitor

    return monitor.run(args.id, name_regex=args.name_regex, exclude=args.exclude,
                       empty_min=args.empty_min, stall_min=args.stall_min,
                       poll=args.poll, target=args.target, project=args.project,
                       rules_path=args.rules)


def cmd_monitor_status(argv: list[str]) -> int:
    if argv:
        print("wakey monitor-status takes no arguments", file=sys.stderr)
        return 2
    from wakey import monitor

    print(monitor.monitor_status())
    return 0


def cmd_hook(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help", "help"):
        print("usage: wakey hook stop --wait S --remote HOST --consumer C "
              "[--format copilot|exit2]\n\nOnly stop exists; it holds a turn open "
              "until a monitor event arrives or --wait expires.")
        return 0
    if not argv or argv[0] != "stop":
        print("usage: wakey hook stop --wait S --remote HOST --consumer C", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="wakey hook stop")
    parser.add_argument("--wait", type=float, default=50.0,
                        help="seconds to hold the turn waiting for an event")
    parser.add_argument("--remote", required=True)
    parser.add_argument("--consumer", required=True)
    parser.add_argument("--format", choices=("copilot", "exit2"), default="copilot",
                        help="copilot: block via stdout JSON (default); "
                             "exit2: exit 2 with the digest on stderr")
    args = parser.parse_args(argv[1:])
    return mcp_server.hook_stop(args.remote, args.consumer, args.wait,
                                args.format)


def cmd_event(argv: list[str]) -> int:
    """Append one stream event by hand: a late report the engine could not send.

    Used when an exit happened while no daemon was running and the automatic
    reconcile window has already passed (``pn_k4_s1``, 2026-12-14). The event has
    the same shape a rule emits, so the plugin routes it to its target exactly
    like a live one; ``late`` marks that it is a backfill.
    """
    if not argv or argv[0] != "add":
        print("usage: wakey event add --job J --rule R [--label L] [--target T] "
              "[--session S] [--project P] [--detail TEXT] [--digest TEXT]",
              file=sys.stderr)
        return 2
    if "--job" not in argv or "--rule" not in argv:
        print("event: --job and --rule are required", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="wakey event add")
    parser.add_argument("--job", required=True, help="job id, e.g. pn_k4_s1")
    parser.add_argument("--rule", required=True,
                        help="rule name, e.g. container_exited")
    parser.add_argument("--label", default="", help="failure label or 'completed'")
    parser.add_argument("--target", default="", help="session:<id> or workspace:<path>")
    parser.add_argument("--session", default="", help="dsh session id, when known")
    parser.add_argument("--project", default="")
    parser.add_argument("--detail", default="", help="one short line of context")
    parser.add_argument("--digest", default="", help="the [wakey] first line")
    args = parser.parse_args(argv[1:])

    from wakey import events, guard

    fields: dict[str, Any] = {"rule": args.rule, "label": args.label or args.rule,
                              "late": True}
    for key in ("target", "session", "project", "detail", "digest"):
        value = str(getattr(args, key) or "")
        if value:
            fields[key] = value
    event = events.append_stream(args.job, "monitor", **fields)
    try:
        guard.audit("event-add", f"job={args.job} rule={args.rule} "
                                 f"target={args.target} seq={event['seq']}")
    except OSError:
        pass
    print(f"event: seq {event['seq']} job {args.job} rule {args.rule}")
    if args.target:
        print(f"target: {args.target}")
    return 0


def cmd_redeliver(argv: list[str]) -> int:
    """Send chosen stream events once more to one dsh session, as one wake.

    Used when a wake went to a retired session (2026-12-15). The originals stay
    in the stream; one new event carries their digests, marked as redelivered,
    and a record under WAKEY_HOME prevents sending the same seq twice to the
    same session.
    """
    parser = argparse.ArgumentParser(prog="wakey redeliver")
    parser.add_argument("--session", required=True, help="target dsh session id")
    parser.add_argument("--remote", default="",
                        help="read the events from this remote's stream (e.g. lab)")
    parser.add_argument("--project", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("seqs", nargs="+", type=int)
    args = parser.parse_args(argv)
    from wakey import events, guard

    by_seq: dict[int, dict[str, Any]] = {}
    seqs = list(dict.fromkeys(args.seqs))
    if args.remote:
        from wakey import remote as remote_mod

        record = remote_mod.get(args.remote)
        args_remote = remote_mod.stream_once_args(min(seqs) - 1)
        proc = remote_mod.ssh_exec(record, args_remote, timeout=120)
        text = proc.stdout or ""
        if getattr(proc, "returncode", 0) != 0:
            print(f"wakey: remote stream failed: {(proc.stderr or text).strip()[:300]}",
                  file=sys.stderr)
            return 2
    else:
        path = state.stream_path()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as err:
            print(f"wakey: cannot read {path}: {err}", file=sys.stderr)
            return 2
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("seq"), int):
            by_seq[item["seq"]] = item
    missing = [seq for seq in seqs if seq not in by_seq]
    if missing:
        print(f"wakey: no stream event with seq {missing}", file=sys.stderr)
        return 2
    record_path = state.home() / "redelivered.json"
    record = read_json(record_path, {}) or {}
    if not isinstance(record, dict):
        record = {}
    already = [seq for seq in seqs if seq in (record.get(args.session) or [])]
    if already:
        print(f"wakey: already redelivered to {args.session}: {already}",
              file=sys.stderr)
        return 2
    parts = ["redelivered: these went to a retired session"]
    project = args.project
    for seq in seqs:
        event = by_seq[seq]
        job = str(event.get("job") or event.get("job_id") or "")
        kind = str(event.get("label") or event.get("type") or "event")
        body = str(event.get("digest") or event.get("label") or event.get("hint") or "")
        parts.append(f"event: {job}#{seq} {kind}\n{body}")
        if not project and event.get("project"):
            project = str(event["project"])
    digest = "\n\n".join(parts)
    if args.dry_run:
        print(digest)
        print(f"dry run: would redeliver {len(seqs)} event(s) to {args.session}")
        return 0
    fields: dict[str, Any] = {
        "rule": "redeliver",
        "label": "redelivered",
        "session": args.session,
        "digest": digest,
        "redelivered_seqs": seqs,
    }
    if project:
        fields["project"] = project
    event = events.append_stream("redelivery", "redeliver", **fields)
    record[args.session] = list(dict.fromkeys((record.get(args.session) or []) + seqs))
    write_json(record_path, record)
    try:
        guard.audit("redeliver", f"session={args.session} seqs={','.join(map(str, seqs))} "
                                 f"stream_seq={event['seq']}")
    except OSError:
        pass
    print(f"redelivered: {len(seqs)} event(s) seq {','.join(map(str, seqs))} "
          f"-> session {args.session}")
    print(f"stream event: seq {event['seq']} id {event['id']}")
    return 0


def cmd_playbook(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help", "help"):
        print("usage: wakey playbook validate <file>\n"
              "       wakey playbook dry-run <file> [--event JSON|FILE] [--sample RULE] "
              "[--attempt N] [--total-attempts N] [--project P]\n\n"
              "validate checks a playbook file; dry-run renders one sample wake without sending it.")
        return 0
    if not argv or argv[0] not in ("validate", "dry-run"):
        print("usage: wakey playbook validate <file>\n"
              "       wakey playbook dry-run <file> [--event JSON|FILE] [--sample RULE] "
              "[--attempt N] [--total-attempts N] [--project P]", file=sys.stderr)
        return 2
    action, rest = argv[0], argv[1:]
    parser = argparse.ArgumentParser(prog=f"wakey playbook {action}")
    parser.add_argument("file")
    parser.add_argument("--event", default="",
                        help="event as inline JSON or a path to a JSON file")
    parser.add_argument("--sample", default="container_exited",
                        choices=("container_exited", "early_error", "queue_empty"),
                        help="built-in sample event when --event is omitted")
    parser.add_argument("--attempt", type=int, default=0,
                        help="attempts already used for this job (0 = first attempt)")
    parser.add_argument("--total-attempts", type=int, default=0,
                        help="playbook wakes already delivered for this job, any label")
    parser.add_argument("--project", default="")
    args = parser.parse_args(rest)

    from wakey import playbook

    try:
        book = playbook.load_file(args.file)
    except playbook.PlaybookError as err:
        print(f"playbook: {err}", file=sys.stderr)
        return 2
    if action == "validate":
        print(f"playbook file: {Path(args.file).resolve()}")
        print(f"project: {book['project'] or '-'}  entries: {len(book['playbooks'])}")
        print(f"exclude_jobs: {', '.join(book['exclude_jobs']) or '-'}  "
              f"max_total_attempts_per_job: {book['max_total_attempts_per_job']}")
        for name, entry in sorted(book["playbooks"].items()):
            labels = ", ".join(entry["labels"]) or "any label"
            print(f"  {name}: mode={entry['mode']} labels={labels} "
                  f"max_attempts={entry['max_attempts']}")
        print("playbook: OK")
        return 0

    if args.event:
        try:
            if args.event.lstrip().startswith("{"):
                event = json.loads(args.event)
            else:
                event = json.loads(Path(args.event).read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            print(f"playbook: cannot read --event: {err}", file=sys.stderr)
            return 2
        if not isinstance(event, dict):
            print("playbook: --event must be a JSON object", file=sys.stderr)
            return 2
    else:
        event = dict(playbook.SAMPLE_EVENT)
        event["project"] = args.project or event.get("project") or ""
        if args.sample == "early_error":
            event.update({"rule": "early_error", "label": "early_error", "seq": 52,
                          "digest": "[wakey] early_error in grid_1e4_005: "
                                    "RuntimeError: shape [768] vs [1024]"})
        elif args.sample == "queue_empty":
            event.update({"rule": "queue_empty", "label": "queue_empty", "seq": 53,
                          "containers": [], "evidence": {"idle_min": 11.0},
                          "digest": "[wakey] queue_empty: no ^<prefix> container for 11 min "
                                    "(watcher drained)"})
    rule = str(event.get("rule") or "")
    label = str(event.get("label") or event.get("type") or "")
    entry = playbook.match(book["playbooks"], rule, label)
    attempts = max(0, args.attempt)
    total = max(0, args.total_attempts)
    block = playbook.compose_block(
        entry, event, attempts, exclude_jobs=book["exclude_jobs"],
        max_total_attempts=book["max_total_attempts_per_job"], total_attempts=total)
    print(f"playbook: mode={block['kind']} rule={rule or '-'} label={label or '-'} "
          f"used={attempts} total={total}/{book['max_total_attempts_per_job']}",
          file=sys.stderr)
    print(playbook.render_message([block]))
    return 0


def cmd_supervise(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: wakey _supervise <job-dir>", file=sys.stderr)
        return 2
    return supervisor.supervise(Path(argv[0]))


def cmd_digest(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey digest")
    parser.add_argument("job_id")
    args = parser.parse_args(argv)
    directory = Path(args.job_id)
    if not directory.is_absolute() and not directory.is_dir():
        directory = state.job_dir(args.job_id)
    if not directory.is_dir():
        print(f"unknown job: {args.job_id}", file=sys.stderr)
        return 2
    print(digest_mod.render_digest(digest_mod.build_digest(directory)))
    return 0


def cmd_jobs(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help", "help"):
        print("usage: wakey jobs\n\nList jobs, status and elapsed time (reaps stale jobs first).")
        return 0
    if argv:
        print("usage: wakey jobs", file=sys.stderr)
        return 2
    reap.reap_all()
    print(digest_mod.render_jobs())
    return 0


def cmd_journal(argv: list[str]) -> int:
    """Print one job's journal, or the wake index."""
    from wakey import journal

    if argv and argv[0] == "note":
        note = argparse.ArgumentParser(prog="wakey journal note")
        note.add_argument("job", nargs="?")
        note.add_argument("text", nargs="?")
        note.add_argument("--text", dest="text_option")
        note.add_argument("--seq", type=int)
        args = note.parse_args(argv[1:])
        text = args.text_option if args.text_option is not None else args.text
        if not args.job or not str(text or "").strip():
            note.error("job and TEXT (or --text TEXT) are required")
        session = os.environ.get(state.ENV_SESSION, "")
        try:
            row = journal.note(args.job, text, session=session, seq=args.seq)
        except journal.JournalError as err:
            print(f"journal: {err}", file=sys.stderr)
            return 2
        print(f"journal: {row['path']}")
        print(f"job: {args.job} seq={row['seq']} kind={row['kind']}"
              f"{' (replaced the auto entry)' if row['replaced'] else ''}")
        return 0
    parser = argparse.ArgumentParser(prog="wakey journal")
    parser.add_argument("job", nargs="?", default="")
    parser.add_argument("--index", action="store_true", help="the one-line-per-wake index")
    parser.add_argument("--tail", type=int, default=20, help="entries to print (default 20)")
    args = parser.parse_args(argv)
    if args.index or not args.job:
        print(journal.render_index(max(1, args.tail)))
        return 0
    try:
        print(journal.render(args.job, max(1, args.tail)))
    except journal.JournalError as err:
        print(f"journal: {err}", file=sys.stderr)
        return 2
    return 0


def cmd_reap(argv: list[str]) -> int:
    usage = "usage: wakey reap\n\nReap stale local job supervisors and print what was recovered."
    if argv and argv[0] in ("-h", "--help", "help"):
        print(usage)
        return 0
    if argv:
        print("wakey reap takes no arguments", file=sys.stderr)
        return 2
    reaped = reap.reap_all()
    if not reaped:
        print("no stale jobs")
        return 0
    for meta in reaped:
        status = meta.get("status")
        if status == "lost":
            print(f"lost {meta.get('id')} (no result from supervisor)")
        else:
            print(f"finished {meta.get('id')} ({status}, result recovered from the container)")
    return 0


def cmd_kill(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey kill")
    parser.add_argument("job_id")
    args = parser.parse_args(argv)
    directory = state.job_dir(args.job_id)
    if not directory.is_dir():
        print(f"unknown job: {args.job_id}", file=sys.stderr)
        return 2
    meta = state.load_meta(directory)
    status = str(meta.get("status") or "")
    if status not in ("starting", "running", "stalled"):
        print(f"job {args.job_id} is already {status or 'unknown'}; nothing to kill")
        return 0
    if meta.get("container"):
        from wakey import docker

        stopped = docker.stop(str(meta["container"]))
        print(f"{'stopped' if stopped else 'could not stop'} container {meta['container']}")
        return 0 if stopped else 1
    pid = meta.get("pid")
    if not pid:
        print("job has no worker pid yet; try again in a moment", file=sys.stderr)
        return 1
    guard.signal_pid(int(pid), meta)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and pid_state(int(pid))[0]:
        time.sleep(0.1)
    if pid_state(int(pid))[0]:
        print(f"worker pid {pid} of {args.job_id} is still alive", file=sys.stderr)
        return 1
    print(f"killed worker pid {pid} of {args.job_id}")
    print("  the supervisor records the exit and publishes the digest")
    return 0


def _profile_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", default=None,
                        help="dsh profile directory (default: $DSH_PROFILE_DIR or the desktop profile)")


def _profile_path(raw: str | None) -> Path:
    return Path(raw) if raw else installer.default_profile()


def cmd_install(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey install")
    _profile_arg(parser)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the diff; touch nothing")
    parser.add_argument("--remote", metavar="HOST", default=None,
                        help="ssh alias or user@host[:port]: install wakey on that server")
    parser.add_argument("--upload-only", action="store_true",
                        help="with --remote: upload the pyz (sha256-checked) and stop; "
                             "no smoke job, remotes.json untouched")
    args = parser.parse_args(argv)
    if args.upload_only and not args.remote:
        parser.error("--upload-only requires --remote")
    if args.remote:
        if args.profile:
            parser.error("--profile does not apply to --remote (the remote is the target)")
        from wakey import remote_install  # lazy: the core never imports the transport
        return remote_install.install(args.remote, dry_run=args.dry_run,
                                      upload_only=args.upload_only)
    return installer.install(_profile_path(args.profile), dry_run=args.dry_run)


def cmd_uninstall(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey uninstall")
    _profile_arg(parser)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the diff; touch nothing")
    parser.add_argument("--remote", metavar="HOST", default=None,
                        help="ssh alias or user@host[:port]: remove that server's install")
    args = parser.parse_args(argv)
    if args.remote:
        if args.profile:
            parser.error("--profile does not apply to --remote (the remote is the target)")
        from wakey import remote_install  # lazy
        return remote_install.uninstall(args.remote, dry_run=args.dry_run)
    return installer.uninstall(_profile_path(args.profile), dry_run=args.dry_run)


def _project_shell(remote_record: dict) -> Any:
    """Adapt ``remote.ssh_shell`` to the ``(rc, out, err)`` seam."""
    from wakey import remote as remote_mod

    def shell(script: str) -> tuple[int, str, str]:
        proc = remote_mod.ssh_shell(remote_record, script)
        out = proc.stdout.decode(errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
        err = proc.stderr.decode(errors="replace") if isinstance(proc.stderr, bytes) else proc.stderr
        return int(proc.returncode), out or "", err or ""

    return shell


def cmd_project(argv: list[str]) -> int:
    from wakey import project

    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: wakey project init|show|validate|set|approve|push|widen [options]")
        return 0
    action, rest = argv[0], argv[1:]
    if action == "init":
        parser = argparse.ArgumentParser(prog="wakey project init")
        parser.add_argument("--project", default="")
        parser.add_argument("--repo", default=None, help="project repo (default: cwd)")
        parser.add_argument("--file", default=None,
                            help="where to write wakey.project.json (default: <repo>/)")
        parser.add_argument("--remote", default=None, metavar="HOST")
        parser.add_argument("--container-prefix", required=True, metavar="PREFIX",
                            help="container name prefix for this project, e.g. proj_ "
                                 "(required: never derived, never shared with another project)")
        parser.add_argument("--data-root", default="")
        parser.add_argument("--workdir", default="")
        parser.add_argument("--target", default="")
        parser.add_argument("--observe", action="store_true",
                            help="write a fixed observe-only config: no mounts, images, "
                                 "GPU allocation or submit permission; no remote probe")
        parser.add_argument("--gpus", default="all",
                            help="all or comma-separated indices, e.g. 2,3 (use --cpu-only for no GPU)")
        parser.add_argument("--cpu-only", action="store_true",
                            help="declare no GPUs at all (gpus.allowed is empty)")
        parser.add_argument("--images", default="",
                            help="comma-separated image IDs (sha256:… or the 12-hex id)")
        parser.add_argument("--inputs", action="append", default=[])
        parser.add_argument("--outputs", action="append", default=[])
        parser.add_argument("--caches", action="append", default=[])
        parser.add_argument("--mount-ro", action="append", default=[], metavar="HOST[:TARGET]",
                            help="read-only mount; the default target is the same path")
        parser.add_argument("--mount-rw", action="append", default=[], metavar="HOST[:TARGET]",
                            help="read-write mount for outputs or caches")
        parser.add_argument("--mount-rw-family", action="append", default=[],
                            metavar="FAMILY:HOST[:TARGET]",
                            help="read-write mount only for one job family (e.g. hf cache)")
        parser.add_argument("--family", action="append", default=[], metavar="NAME:TIMEOUT_MIN:OUTPUT_GB",
                            help="job family with its own timeout (2x measured) and output size")
        parser.add_argument("--default-family", default="default")
        parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
        parser.add_argument("--env-whitelist", action="append", default=[], metavar="KEY")
        parser.add_argument("--legacy-pattern", action="append", default=[],
                            help="watch-only container regex with a (?P<job>...) group")
        parser.add_argument("--min-free-mib", type=int, default=23000)
        parser.add_argument("--max-concurrent", type=int, default=None)
        parser.add_argument("--min-free-gb", type=int, default=None)
        parser.add_argument("--disk-headroom", type=float, default=1.5)
        parser.add_argument("--cpus", default="", help="optional cap, only after measuring")
        parser.add_argument("--memory", default="", help="optional cap, only after measuring")
        parser.add_argument("--shm", default="", help="optional --shm-size")
        parser.add_argument("--force", action="store_true")
        args = parser.parse_args(rest)
        if args.cpu_only and args.gpus != "all":
            parser.error("--cpu-only cannot be combined with --gpus")

        repo = str(Path(args.repo).resolve()) if args.repo else str(Path.cwd().resolve())
        project_name = args.project or Path(repo).name.lower().replace(".", "-")
        target = str(Path(args.file)) if args.file else str(Path(repo) / project.FILE_NAME)
        if Path(target).exists() and not args.force:
            print(f"project: {target} already exists; pass --force to overwrite", file=sys.stderr)
            return 3

        if args.observe:
            launch_settings = (
                args.cpu_only, args.images, args.inputs, args.outputs, args.caches,
                args.mount_ro, args.mount_rw, args.mount_rw_family, args.family, args.env,
                args.env_whitelist, args.legacy_pattern, args.max_concurrent is not None,
                args.min_free_gb is not None, args.cpus, args.memory, args.shm,
                args.gpus != "all", args.min_free_mib != 23000, args.disk_headroom != 1.5,
                args.default_family != "default",
            )
            if any(launch_settings):
                print("project: --observe writes a fixed observe-only config; "
                      "remove launch settings (--gpus/--cpu-only/--images/--mount-*/"
                      "--family/--env/limits)", file=sys.stderr)
                return 2
            from wakey import remote as remote_mod

            remotes = remote_mod.load_remotes()
            remote_name = args.remote or (next(iter(remotes)) if len(remotes) == 1 else "")
            if not remote_name:
                print("project: pass --remote (configured: %s)"
                      % (", ".join(sorted(remotes)) or "none"), file=sys.stderr)
                return 2
            try:
                remote_mod.get(remote_name)
            except remote_mod.RemoteError as err:
                print(f"project: {err}", file=sys.stderr)
                return 1
            data_root = args.data_root or "/data/michael"
            config: dict[str, Any] = {
                "version": project.VERSION,
                "project": project_name,
                "owner": "michael",
                "repo": repo,
                "remote": remote_name,
                "target": args.target or f"workspace:{repo}",
                "data_root": data_root,
                "workdir": args.workdir or f"/data/{project_name}",
                "container": {"prefix": args.container_prefix},
                "mounts": {"ro": [], "rw": [], "rw_by_family": {}},
                "gpus": {"allowed": [], "max_concurrent": 0},
                "images": {"allow": [], "pull": "never"},
                "permissions": {"submit": False},
                "families": {"default": {
                    "timeout_min": 10, "output_gb": 0.01, "max_concurrent": 1,
                }},
                "default_family": "default",
                "plans": {},
                # Observer-only first projects adopt agent-launched containers
                # without being able to launch any.  Keep the rules that can
                # catch a hung container (stall 30 min, CPU/unknown log_silent
                # 40 min) plus early_error and disk_low, with dense's limits.
                # queue_empty and eta_exceeded only add token-costing wakes.
                "rules": {
                    "queue_empty": {"enabled": False},
                    "stall": {"enabled": True, "stall_min": 30.0},
                    "log_silent": {"enabled": True, "silent_min": 40.0},
                    "early_error": {"enabled": True},
                    "disk_low": {"enabled": True, "path": data_root, "min_free_gb": 50.0},
                    "eta_exceeded": {"enabled": False},
                },
                "monitor": {"poll": 10},
            }
            try:
                saved = project.save(target, config)
                loaded = project.load(saved)
            except project.ProjectError as err:
                print(f"project: {err}", file=sys.stderr)
                return 2
            print(f"project file: {saved}")
            for line in project.summary(loaded):
                print(f"  {line}")
            return 0

        from wakey import project_probe, remote as remote_mod

        remotes = remote_mod.load_remotes()
        remote_name = args.remote or (next(iter(remotes)) if len(remotes) == 1 else "")
        if not remote_name:
            print("project: pass --remote (configured: %s)"
                  % (", ".join(sorted(remotes)) or "none"), file=sys.stderr)
            return 2
        try:
            record = remote_mod.get(remote_name)
            probed = project_probe.probe(_project_shell(record), repo=repo,
                                         data_root=args.data_root, workdir="")
        except (remote_mod.RemoteError, project_probe.ProbeError) as err:
            print(f"project: {err}", file=sys.stderr)
            return 1

        if args.cpu_only:
            gpus: Any = []
        elif args.gpus == "all":
            gpus: Any = list(probed["gpu_ids"])
        elif args.gpus in ("none", ""):
            gpus = []
        else:
            try:
                gpus = [int(item) for item in args.gpus.split(",") if item.strip()]
            except ValueError:
                print(f"project: --gpus must be 'all', 'none' or indices, got {args.gpus!r}",
                      file=sys.stderr)
                return 2

        images = [item.strip() for item in args.images.split(",") if item.strip()]
        if not images:
            print("project: pass --images with pinned image IDs; on the server:",
                  file=sys.stderr)
            for row in probed.get("image_rows") or []:
                print(f"  {row['id']}  {row['tag']}", file=sys.stderr)
            return 2

        families: dict[str, Any] = {}
        for item in args.family:
            parts = item.split(":")
            if len(parts) != 3:
                print(f"project: --family expects NAME:TIMEOUT_MIN:OUTPUT_GB, got {item!r}",
                      file=sys.stderr)
                return 2
            name, timeout, output = parts
            try:
                families[name] = {"timeout_min": int(timeout), "output_gb": float(output)}
            except ValueError:
                print(f"project: --family numbers are wrong in {item!r}", file=sys.stderr)
                return 2
        if not families:
            families = {args.default_family: {"timeout_min": 60, "output_gb": 5}}

        rw_by_family: dict[str, list[str]] = {}
        for item in args.mount_rw_family:
            family, _, spec = item.partition(":")
            if not family or not spec:
                print(f"project: --mount-rw-family expects FAMILY:HOST[:TARGET], got {item!r}",
                      file=sys.stderr)
                return 2
            rw_by_family.setdefault(family, []).append(spec)

        env: dict[str, str] = {}
        for item in args.env:
            if "=" not in item:
                print(f"project: --env expects KEY=VALUE, got {item!r}", file=sys.stderr)
                return 2
            key, value = item.split("=", 1)
            env[key.strip()] = value

        resources: dict[str, str] = {}
        for name in ("cpus", "memory", "shm"):
            value = getattr(args, name)
            if value:
                resources[name] = value

        config: dict[str, Any] = {
            "version": project.VERSION,
            "project": project_name,
            "owner": probed["owner"],
            "repo": repo,
            "remote": remote_name,
            "target": args.target,
            "data_root": probed["data_root"],
            "workdir": args.workdir or probed["workdir"] or probed["data_root"],
            "container": {"prefix": args.container_prefix,
                          "legacy_patterns": args.legacy_pattern},
            "mounts": {"ro": args.mount_ro, "rw": args.mount_rw,
                       "rw_by_family": rw_by_family},
            "resources": resources,
            "gpus": {"allowed": gpus, "min_free_mib": args.min_free_mib, "free_polls": 2,
                     "max_concurrent": (args.max_concurrent if args.max_concurrent is not None
                                        else (1 if args.cpu_only else 4))},
            "families": families,
            "default_family": args.default_family,
            "images": {"allow": images, "pull": "never"},
            "inputs": args.inputs,
            "outputs": args.outputs,
            "caches": args.caches,
            "disk": {"min_free_gb": args.min_free_gb if args.min_free_gb is not None else 50,
                     "headroom": args.disk_headroom},
            "env": env,
            "env_whitelist": sorted(set(args.env_whitelist) | set(env)),
            "plans": {},
            "rules": {},
            "wake": {"cap_per_hour": 6},
            "monitor": {"poll": 60, "exclude": [], "cap_per_rule_per_hour": 3},
        }
        try:
            saved = project.save(target, config)
        except project.ProjectError as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        print(f"project file: {saved}")
        loaded = project.load(saved)
        for line in project.summary(loaded):
            print(f"  {line}")
        if gpus and not probed["gpu_ids"]:
            print("  warning: nvidia-smi listed no GPUs (or is missing); a real job will refuse")
        host_workdir = project.host_path(loaded, loaded["workdir"]) or loaded["workdir"]
        try:
            rc, out, _ = _project_shell(record)(f"test -d {host_workdir} && echo yes || echo no")
            exists = (out or "").strip().endswith("yes")
        except remote_mod.RemoteError as err:
            print(f"  warning: could not check {host_workdir}: {err}")
        else:
            if not exists:
                print(f"  warning: {host_workdir} (host path of workdir "
                      f"{loaded['workdir']}) does not exist on the server yet")
        print("probes (read-only):")
        for item in probed["probes"]:
            print(f"  [{item['rc']}] {item['script']}")
            if item["out"]:
                print(f"       -> {item['out'].splitlines()[0][:120]}")
        return 0

    if action == "set":
        parser = argparse.ArgumentParser(prog="wakey project set")
        parser.add_argument("key", help="only container.prefix is settable today")
        parser.add_argument("value")
        parser.add_argument("--file", default=None)
        args = parser.parse_args(rest)
        if args.key != "container.prefix":
            print(f"project: unknown key {args.key!r}; only container.prefix is settable",
                  file=sys.stderr)
            return 2
        path = Path(args.file) if args.file else project.find()
        if path is None or not Path(path).is_file():
            print("project: no wakey.project.json found (pass --file)", file=sys.stderr)
            return 2
        try:
            config = project.load(path)
            updated = project.set_container_prefix(config, args.value)
            saved = project.save(path, updated)
        except project.ProjectError as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        print(f"project file: {saved}")
        for line in project.summary(updated):
            print(f"  {line}")
        return 0

    if action == "approve":
        parser = argparse.ArgumentParser(prog="wakey project approve")
        parser.add_argument("--family", required=True)
        parser.add_argument("--cmd-file", default=None)
        parser.add_argument("--gpus", default="all")
        parser.add_argument("--card-hours", type=float, required=True)
        parser.add_argument("--seeds", default="0")
        parser.add_argument("--approval-text", required=True, metavar="TEXT",
                            help="the user's exact words; only the user runs this command")
        parser.add_argument("--approved-by", default="user")
        parser.add_argument("--at", default="", help="ISO time of the approval (UTC)")
        parser.add_argument("--file", default=None)
        args = parser.parse_args(rest)
        path = Path(args.file) if args.file else project.find()
        if path is None or not Path(path).is_file():
            print("project: no wakey.project.json found (pass --file)", file=sys.stderr)
            return 2
        from wakey import remote as remote_mod
        try:
            command = remote_mod.read_cmd_file(args.cmd_file) if args.cmd_file else []
        except (OSError, remote_mod.RemoteError) as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        if not command:
            print("project: pass --cmd-file with the exact command the plan approves",
                  file=sys.stderr)
            return 2
        session = os.environ.get("DSH_SESSION_ID") or "terminal"
        try:
            gpus = _parse_gpu_flag(args.gpus) or []
            seeds = [int(item) for item in args.seeds.split(",") if item.strip()]
            config = project.load(path)
            updated = project.approve_plan(
                config, args.family, command, gpus,
                card_hours=args.card_hours, seeds=seeds, approved_by=args.approved_by,
                approved_at=args.at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                approval_text=args.approval_text, session=session)
            saved = project.save(path, updated)
        except (project.ProjectError, ValueError) as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        digest = project.job_config_hash(updated, command, gpus, args.family)
        _audit_plan_approval(args.family, digest, args.approval_text, session)
        print(f"project file: {saved}")
        print(f"plan: {args.family}  config sha256 {digest}  {args.card_hours:g} card-hours  "
              f"seeds {seeds}")
        print(f"approval: session {session} recorded in the audit log")
        print("approve: recorded (a changed command, image, env, mount or GPU set needs a new one)")
        return 0


    if action == "push":
        from wakey import remote as remote_mod

        parser = argparse.ArgumentParser(prog="wakey project push")
        parser.add_argument("file", nargs="?", default=None)
        parser.add_argument("--remote", default=None, metavar="HOST")
        args = parser.parse_args(rest)
        path = Path(args.file) if args.file else project.find()
        if path is None or not Path(path).is_file():
            print("project: no wakey.project.json found (pass a path)", file=sys.stderr)
            return 2
        try:
            config = project.load(path)
            name = str(config.get("project") or "")
            if not name:
                raise project.ProjectError("the file has no project name")
            remote_name = args.remote or str(config.get("remote") or "")
            if not remote_name:
                raise project.ProjectError("pass --remote HOST (the file names no remote)")
            data = path.read_bytes()
            print("config upload: " + remote_mod.project_config_command(
                remote_mod.get(remote_name), str(remote_mod.get(remote_name)["dir"]), name))
            result = remote_mod.upload_project_config(remote_name, name, data)
        except (project.ProjectError, remote_mod.RemoteError) as err:
            print(f"project: {err}", file=sys.stderr)
            return 1
        print(f"uploaded: {result['path']}  sha256 {result['sha256']}")
        print(f"local:    {path}  sha256 {remote_mod.sha256_bytes(data)}")
        print("project push: done (a new daemon reads it at start; a running observer "
              "only hot-reloads allowed family changes; use `project widen` for an operator change)")
        return 0

    if action == "widen":
        from wakey import remote as remote_mod

        parser = argparse.ArgumentParser(prog="wakey project widen")
        parser.add_argument("file", nargs="?", default=None)
        parser.add_argument("--remote", default=None, metavar="HOST")
        parser.add_argument("--wait-s", type=float, default=30.0,
                            help="seconds to wait for the old observer to exit (default 30)")
        args = parser.parse_args(rest)
        if "DSH_SESSION_ID" in os.environ:
            print(
                "project widen: refused: DSH_SESSION_ID is set, so this is an agent session; "
                "run `wakey project widen` from an ordinary PowerShell with DSH_SESSION_ID "
                "unset; nothing changed",
                file=sys.stderr,
            )
            return 2
        path = Path(args.file) if args.file else project.find()
        if path is None or not Path(path).is_file():
            print("project: no wakey.project.json found (pass a path)", file=sys.stderr)
            return 2
        try:
            config = project.load(path)
            name = str(config.get("project") or "")
            if not name:
                raise project.ProjectError("the file has no project name")
            if not project.submit_allowed(config):
                raise project.ProjectError(
                    "widen needs permissions.submit=true in the local file; nothing changed")
            remote_name = args.remote or str(config.get("remote") or "")
            if not remote_name:
                raise project.ProjectError("pass --remote HOST (the file names no remote)")
            data = path.read_bytes()
            displayed = remote_mod.project_config_command(
                remote_mod.get(remote_name), str(remote_mod.get(remote_name)["dir"]), name)
            print("operator widen: " + displayed)
            result = remote_mod.widen_project_config(
                remote_name, name, data, wait_s=args.wait_s)
        except remote_mod.RemoteError as err:
            print(f"project: {err}", file=sys.stderr)
            return 1
        except project.ProjectError as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        uploaded = result["upload"]
        print("old observer(s) stopped: " + (", ".join(result["stopped"]) or "none"))
        print(f"uploaded: {uploaded['path']}  sha256 {uploaded['sha256']}")
        print(f"local:    {path}  sha256 {remote_mod.sha256_bytes(data)}")
        print("project widen: done; the project agent's next `wakey up` starts "
              "a fresh observer from this config")
        return 0

    if action in ("show", "validate"):
        parser = argparse.ArgumentParser(prog=f"wakey project {action}")
        parser.add_argument("file", nargs="?", default=None)
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(rest)
        path = Path(args.file) if args.file else project.find()
        if path is None or not Path(path).is_file():
            print("project: no wakey.project.json found (pass a path)", file=sys.stderr)
            return 2
        try:
            config = project.load(path)
        except project.ProjectError as err:
            print(f"project: {err}", file=sys.stderr)
            return 2
        if action == "validate":
            print(f"project file: {path}")
            for line in project.summary(config):
                print(f"  {line}")
            print("project: OK")
            return 0
        if args.json:
            print(json.dumps(config, indent=2))
        else:
            print(f"project file: {path}")
            for line in project.summary(config):
                print(line)
        return 0
    print(f"unknown project action: {action}", file=sys.stderr)
    return 2


def _parse_gpu_flag(raw: str) -> list[int] | None:
    """``none`` -> [], ``all`` -> None (default), ``2,3`` -> [2, 3]."""
    if raw == "all":
        return None
    if raw in ("none", ""):
        return []
    try:
        return [int(item) for item in raw.split(",") if item.strip()]
    except ValueError:
        raise ValueError(f"gpus must be 'all', 'none' or indices, got {raw!r}") from None


def cmd_submit(argv: list[str]) -> int:
    from wakey import preflight, project, remote as remote_mod

    options, command = _split_dash(argv)
    parser = argparse.ArgumentParser(prog="wakey submit")
    parser.add_argument("--project-file", default=None)
    parser.add_argument("--remote", default=None, metavar="HOST")
    parser.add_argument("--name", default="")
    parser.add_argument("--cmd-file", default=None)
    parser.add_argument("--gpus", default="all",
                        help="all or comma-separated indices, e.g. 2,3 (use --cpu-only for no GPU)")
    parser.add_argument("--cpu-only", action="store_true")
    parser.add_argument("--family", default=None, help="job family from the project file")
    parser.add_argument("--timeout-min", type=int, default=0)
    parser.add_argument("--expect", default="",
                        help="what the job should produce (free text, one line)")
    parser.add_argument("--expect-min", type=float, default=0.0,
                        help="expected wall time in minutes (checkpoint fallback)")
    parser.add_argument("--input", action="append", default=[], dest="inputs")
    parser.add_argument("--output", action="append", default=[], dest="outputs")
    parser.add_argument("--dry-run", action="store_true",
                        help="run the read-only preflight and print the argv; queue nothing")
    parser.add_argument("--chain", default="", help="chain name this job belongs to")
    parser.add_argument("--after", action="append", default=[], dest="after",
                        metavar="JOB_ID", help="queue the job behind this job (repeatable)")
    parser.add_argument("--mode", default="", choices=["", "agent", "chain"])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(options)

    if args.cmd_file:
        if command:
            parser.error("use either --cmd-file or a command after --, not both")
        try:
            command = remote_mod.read_cmd_file(args.cmd_file)
        except (OSError, remote_mod.RemoteError) as err:
            parser.error(str(err))
    if not command:
        parser.error("missing command after -- (or --cmd-file)")

    path = Path(args.project_file) if args.project_file else project.find()
    if path is None or not Path(path).is_file():
        print("submit: no wakey.project.json found (run wakey project init)", file=sys.stderr)
        return 2
    try:
        config = project.load(path)
        gpus = _parse_gpu_flag(args.gpus)
    except (project.ProjectError, ValueError) as err:
        print(f"submit: {err}", file=sys.stderr)
        return 2
    if not project.submit_allowed(config):
        print(
            f"submit: refused: project {config['project']!r} has no submit rights "
            "(permissions.submit is false); the operator must widen it with `wakey project widen`",
            file=sys.stderr)
        return 3
    if args.cpu_only:
        gpus = []
    try:
        family = project.family_for(config, args.family)
    except project.ProjectError as err:
        print(f"submit: {err}", file=sys.stderr)
        return 2
    if args.timeout_min:
        families = dict(config["families"])
        families[family] = dict(families[family], timeout_min=args.timeout_min)
        config["families"] = families

    job = args.name or (Path(args.cmd_file).stem if args.cmd_file else "job")
    # Plan-level GPU approval: a GPU job must match an approved plan for its
    # family and this exact configuration (image, argv, env, mounts, card set).
    wanted = list(gpus) if gpus is not None else list(config["gpus"]["allowed"])
    plan_ok, plan_reason = project.plan_check(config, command, wanted, family)
    if not plan_ok:
        print(f"submit: refused: {plan_reason}", file=sys.stderr)
        return 3
    remote_name = args.remote or config["remote"]
    if not remote_name:
        print("submit: no remote in the project file and no --remote", file=sys.stderr)
        return 2
    try:
        record = remote_mod.get(remote_name)
    except remote_mod.RemoteError as err:
        print(f"submit: {err}", file=sys.stderr)
        return 2

    print(f"project: {config['project']}  job: {job}  remote: {remote_name}")
    print(f"family: {family}  timeout {project.timeout_for(config, family)} min  "
          f"disk floor {project.disk_threshold_gb(config, family):.1f} GB")
    print(f"plan: {plan_reason}")
    if not args.dry_run:
        return _submit_live(args, config, command, wanted, family, remote_name, record, job)
    print("mode: dry run (read-only preflight; nothing queued, nothing launched)")
    try:
        result = preflight.run(_project_shell(record), config, command, job,
                               gpus=gpus, wakey_dir=str(record.get("dir") or ""),
                               family=family,
                               inputs=args.inputs or None, outputs=args.outputs or None)
    except project.ProjectError as err:
        print(f"submit: {err}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1

    print("preflight:")
    for check in result["checks"]:
        print(f"  {'OK  ' if check['ok'] else 'FAIL'} {check['name']}: {check['detail']}")
    print("gpus:")
    for row in result["gpus"]["rows"]:
        state = "free" if row["free"] else ("busy" if row["busy"] else "low memory")
        procs = ", ".join(f"{proc['pid']}:{proc['name']}" for proc in row["procs"]) or "-"
        print(f"  gpu{row['index']}: {state}  free {row['free_mib']} MiB  procs {procs}")
    print(f"  {result['gpus']['verdict']}")
    if result["argv"]:
        quoted = " ".join(shlex.quote(part) for part in result["argv"])
        print("docker argv (not run):")
        print(f"  docker {quoted}")
        if result["unchecked_command"]:
            print("  note: no .py/.sh entry point to syntax-check (unchecked_command)")
    print(f"submit: {'preflight passed' if result['ok'] else 'preflight FAILED'}")
    return 0 if result["ok"] else 1


def _tuple(proc: Any) -> tuple[int, str, str]:
    return int(getattr(proc, "returncode", 1)), str(getattr(proc, "stdout", "") or ""), \
        str(getattr(proc, "stderr", "") or "")


def _submit_live(args: argparse.Namespace, config: dict, command: list[str],
                 gpus: list[int], family: str, remote_name: str, record: dict,
                 job: str) -> int:
    """Submit for real: upload one envelope, let the server record the row."""
    from wakey import queue as queue_mod
    from wakey import remote as remote_mod

    spec = {
        "job_id": queue_mod.new_job_id(config["project"]),
        "name": job,
        "family": family,
        "command": command,
        "gpus": list(gpus or []),
        "env": {},
        "chain": args.chain,
        "deps": list(args.after),
        "mode": args.mode or "",
        "expect": args.expect,
        "expect_min": args.expect_min or None,
        "inputs": args.inputs,
        "outputs": args.outputs,
        "submitted_by": f"{remote_mod.CLIENT_HOST}:"
                        f"{os.environ.get('DSH_SESSION_ID') or 'terminal'}",
        "submitted_at": queue_mod.iso(),
    }
    if args.timeout_min:
        spec["timeout_min"] = int(args.timeout_min)
    shell = lambda script: _tuple(remote_mod.ssh_shell(record, script, timeout=60))
    run = lambda argv: _tuple(remote_mod.ssh_exec(record, argv, timeout=600))
    try:
        row = queue_mod.submit(shell, run, config, spec)
    except queue_mod.QueueError as err:
        print(f"submit: {err}", file=sys.stderr)
        return err.code
    if args.json:
        print(json.dumps(row, indent=2, sort_keys=True))
    else:
        print(f"job: {row['job_id']}")
        print(f"  status: {row['status']}  family: {row['family']}  "
              f"gpus: {row['gpus'] or 'cpu'}  container: {row['container']}")
        print(f"  reason: {row['reason']}")
        print("  note: no dispatcher yet — the row waits, nothing is launched")
    if row["status"] in ("ready", "pending"):
        return 0
    print(f"submit: the job is {row['status']}; fix the reason above and resubmit",
          file=sys.stderr)
    return 1


def cmd_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey doctor")
    _profile_arg(parser)
    args = parser.parse_args(argv)
    counts = {"failures": 0, "warnings": 0}
    installer.doctor(_profile_path(args.profile), defer_summary=True, stats=counts)
    from wakey import remote_install  # lazy
    failures = remote_install.doctor_remotes(stats=counts)
    total_failures = counts["failures"] + len(failures)
    print("")
    print(f"doctor: {total_failures} failure(s), {counts['warnings']} warning(s)")
    return 1 if total_failures else 0


def cmd_docker(argv: list[str]) -> int:
    """Guarded docker helpers for test containers (server side): run and rm."""
    from wakey import docker  # lazy: only the server runs containers

    if argv and argv[0] in ("-h", "--help", "help"):
        print("usage: wakey docker run --image IMAGE --name NAME [--mount HOST:TARGET]... "
              "-- COMMAND...\n       wakey docker rm --name NAME\n\n"
              "Only guarded test-container run and rm exist; status/logs/stop are not commands.")
        return 0
    options, command = _split_dash(argv)
    if not options:
        raise SystemExit("usage: wakey docker run|rm ...")
    action, rest = options[0], options[1:]
    if action == "run":
        parser = argparse.ArgumentParser(prog="wakey docker run")
        parser.add_argument("--image", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--mount", action="append", default=[], metavar="HOST:TARGET")
        args = parser.parse_args(rest)
        if not command:
            parser.error("missing command after --")
        mounts = []
        for raw in args.mount:
            host, sep, target = raw.partition(":")
            if not sep or not host or not target:
                parser.error(f"--mount wants HOST:TARGET, got {raw!r}")
            mounts.append((host, target))
        print(docker.launch(args.image, command, name=args.name, mounts=mounts))
        return 0
    if action == "rm":
        parser = argparse.ArgumentParser(prog="wakey docker rm")
        parser.add_argument("--name", required=True)
        args = parser.parse_args(rest)
        removed = docker.remove(args.name)
        print(f"{'removed' if removed else 'could not remove'} container {args.name}")
        return 0 if removed else 1
    raise SystemExit(f"unknown docker action: {action}")


def _queue_project(name: str) -> str:
    """Resolve ``--project``: the named queue dir, or the only one that exists."""
    from wakey import queue as queue_mod

    root = state.home() / queue_mod.QUEUE_DIR
    names = sorted(path.name for path in root.iterdir() if path.is_dir()) \
        if root.is_dir() else []
    if name:
        if name not in names:
            raise queue_mod.QueueError(
                f"no queue for project {name!r} on this host (have: "
                f"{', '.join(names) or 'none'})", 2)
        return name
    if len(names) == 1:
        return names[0]
    raise queue_mod.QueueError(
        f"pass --project (queues here: {', '.join(names) or 'none'})", 2)


def _queue_add(args: argparse.Namespace) -> int:
    from wakey import project as project_mod
    from wakey import queue as queue_mod

    try:
        row = queue_mod.add_from_file(args.file)
    except queue_mod.QueueError as err:
        print(f"queue: {err}", file=sys.stderr)
        return err.code
    except (project_mod.ProjectError, ValueError) as err:
        print(f"queue: {err}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(row, indent=2, sort_keys=True))
    else:
        print(f"job: {row['job_id']}")
        print(f"  status: {row['status']}  family: {row['family']}  "
              f"gpus: {row['gpus'] or 'cpu'}  container: {row['container']}")
        print(f"  reason: {row['reason']}")
        print("  note: nothing is launched until the dispatcher exists (phase 3)")
    return 0 if row["status"] in ("ready", "pending") else 1


def cmd_queue(argv: list[str]) -> int:
    from wakey import queue as queue_mod

    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: wakey queue add --file F [--json]\n"
              "       wakey queue list [--project P] [--json]\n"
              "       wakey queue pause|resume [--project P] [--reason TEXT]")
        return 0
    action, rest = argv[0], argv[1:]
    if action == "add":
        parser = argparse.ArgumentParser(prog="wakey queue add")
        parser.add_argument("--file", required=True,
                            help="uploaded submit envelope (config + spec)")
        parser.add_argument("--json", action="store_true")
        return _queue_add(parser.parse_args(rest))
    if action in ("list", "ls"):
        parser = argparse.ArgumentParser(prog="wakey queue list")
        parser.add_argument("--project", default="")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(rest)
        try:
            name = _queue_project(args.project)
            data = queue_mod.summary(name)
        except queue_mod.QueueError as err:
            print(f"queue: {err}", file=sys.stderr)
            return err.code
        if args.json:
            print(json.dumps(data, indent=2, sort_keys=True))
        else:
            print(queue_mod.render_status(data))
        return 0
    if action in ("pause", "resume"):
        parser = argparse.ArgumentParser(prog=f"wakey queue {action}")
        parser.add_argument("--project", default="")
        parser.add_argument("--reason", default="")
        args = parser.parse_args(rest)
        try:
            name = _queue_project(args.project)
            data = (queue_mod.pause if action == "pause" else queue_mod.resume)(
                name, reason=args.reason)
        except queue_mod.QueueError as err:
            print(f"queue: {err}", file=sys.stderr)
            return err.code
        print(f"queue {name}: paused={data['paused']} at {data['at']}")
        return 0
    print(f"queue: unknown action {action!r}", file=sys.stderr)
    return 2


def cmd_status(argv: list[str]) -> int:
    from wakey import queue as queue_mod

    parser = argparse.ArgumentParser(prog="wakey status")
    parser.add_argument("job_id", nargs="?", default="")
    parser.add_argument("--project", default="")
    parser.add_argument("--chain", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        name = _queue_project(args.project)
        if args.chain:
            print(json.dumps(queue_mod.chain_status(name, args.chain), indent=2,
                             sort_keys=True))
            return 0
        if args.job_id:
            row = queue_mod.find_job(name, args.job_id)
            if args.json:
                print(json.dumps(row, indent=2, sort_keys=True))
            else:
                print(queue_mod.render_status(
                    {"project": name, "queue_dir": str(queue_mod.queue_root(name)),
                     "paused": queue_mod.is_paused(name),
                     "counts": {str(row["status"]): 1}, "jobs": [row], "chains": []},
                    job_id=args.job_id))
            return 0
        data = queue_mod.summary(name)
    except queue_mod.QueueError as err:
        print(f"status: {err}", file=sys.stderr)
        return err.code
    print(json.dumps(data, indent=2, sort_keys=True) if args.json
          else queue_mod.render_status(data))
    return 0


def cmd_cancel(argv: list[str]) -> int:
    from wakey import queue as queue_mod

    parser = argparse.ArgumentParser(prog="wakey cancel")
    parser.add_argument("job_id")
    parser.add_argument("--project", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        name = _queue_project(args.project)
        row = queue_mod.cancel_job(name, args.job_id, reason=args.reason)
    except queue_mod.QueueError as err:
        print(f"cancel: {err}", file=sys.stderr)
        return err.code
    if args.json:
        print(json.dumps(row, indent=2, sort_keys=True))
    else:
        print(f"cancel: {row['job_id']} is now {row['status']} ({row['reason']})")
        print(f"  flag: {state.job_dir(row['job_id']) / 'CANCEL'} (the daemon stops the "
              "container; nothing is killed)")
    return 0


def _run_remote_wakey(remote_name: str, args: list[str]) -> int:
    """Run one ``wakey <args>`` on the server and pass through its output."""
    from wakey import remote as remote_mod

    try:
        proc = remote_mod.ssh_exec(remote_mod.get(remote_name), args, timeout=180)
    except remote_mod.RemoteError as err:
        print(f"remote: {err}", file=sys.stderr)
        return 2
    sys.stdout.write(proc.stdout or "")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return int(proc.returncode)


def cmd_remote(argv: list[str]) -> int:
    from wakey import remote as remote_mod  # lazy: the core never imports the transport

    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: wakey remote run|watch|stream|list <name> [options]")
        return 0
    action, rest = argv[0], argv[1:]
    if action in ("list", "ls"):
        remotes = remote_mod.load_remotes()
        if not remotes:
            print("no remotes in remotes.json")
            return 0
        for name, item in remotes.items():
            print(f"{name}: ssh {item.get('ssh')} dir {item.get('dir')} "
                  f"home {item.get('home')} pyz {item.get('pyz')}")
        return 0
    if action == "status":
        parser = argparse.ArgumentParser(prog="wakey remote status")
        parser.add_argument("remote")
        parser.add_argument("job_id", nargs="?", default="")
        parser.add_argument("--project", default="")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(rest)
        forwarded = ["status"]
        if args.project:
            forwarded += ["--project", args.project]
        if args.json:
            forwarded.append("--json")
        if args.job_id:
            forwarded.append(args.job_id)
        return _run_remote_wakey(args.remote, forwarded)
    if action == "cancel":
        parser = argparse.ArgumentParser(prog="wakey remote cancel")
        parser.add_argument("remote")
        parser.add_argument("job_id", metavar="job-or-row-id",
                            help="row id, or a job name with exactly one active row")
        parser.add_argument("--project", default="")
        parser.add_argument("--reason", default="")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(rest)
        forwarded = ["cancel", args.job_id]
        if args.project:
            forwarded += ["--project", args.project]
        if args.reason:
            forwarded += ["--reason", args.reason]
        if args.json:
            forwarded.append("--json")
        return _run_remote_wakey(args.remote, forwarded)
    if action == "queue":
        parser = argparse.ArgumentParser(prog="wakey remote queue")
        parser.add_argument("queue_action", choices=["list", "pause", "resume"])
        parser.add_argument("remote")
        parser.add_argument("--project", default="")
        parser.add_argument("--reason", default="")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(rest)
        forwarded = ["queue", args.queue_action]
        if args.project:
            forwarded += ["--project", args.project]
        if args.reason:
            forwarded += ["--reason", args.reason]
        if args.json:
            forwarded.append("--json")
        return _run_remote_wakey(args.remote, forwarded)
    if action == "run":
        options, command = _split_dash(rest)
        parser = argparse.ArgumentParser(prog="wakey remote run")
        parser.add_argument("remote")
        parser.add_argument("--name", default="")
        parser.add_argument("--cwd", default=None)
        parser.add_argument("--test", action="store_true",
                            help="mark the remote job as a test job (concurrency cap)")
        parser.add_argument("--cmd-file", default=None,
                            help="file with the server command (JSON list or one argv per line)")
        parser.add_argument("--expect", action="append", default=[], metavar="GLOB",
                            help="file or glob the job must produce; the digest checks it")
        args = parser.parse_args(options)
        if args.cmd_file:
            if command:
                parser.error("use either --cmd-file or a command after --, not both")
            try:
                command = remote_mod.read_cmd_file(args.cmd_file)
            except (OSError, remote_mod.RemoteError) as err:
                parser.error(str(err))
        if not command:
            parser.error("missing command after --")
        info = remote_mod.run_command(args.remote, command, job_name=args.name,
                                      cwd=args.cwd, test=args.test, expect=args.expect)
        print(f"job: {info['job_id']}")
        print(f"  remote: {info['remote']}")
        return 0
    if action == "watch":
        parser = argparse.ArgumentParser(prog="wakey remote watch")
        parser.add_argument("remote")
        parser.add_argument("--container", default=None)
        parser.add_argument("--name", default="")
        parser.add_argument("--cmd-file", default=None,
                            help="file with the watch argv (JSON list or one argv per line)")
        args = parser.parse_args(rest)
        if args.cmd_file:
            try:
                server_args = remote_mod.read_cmd_file(args.cmd_file)
            except (OSError, remote_mod.RemoteError) as err:
                parser.error(str(err))
        elif args.container:
            server_args = remote_mod.watch_server_args(args.container, args.name)
        else:
            parser.error("watch needs --container or --cmd-file")
        info = remote_mod.watch_command(args.remote, server_args)
        print(info["stdout"].rstrip())
        return 0 if info["job_id"] else 1
    if action == "daemon":
        import shlex as shlex_mod

        parser = argparse.ArgumentParser(prog="wakey remote daemon")
        parser.add_argument("remote")
        parser.add_argument("--project", default="",
                            help="project name; --status uses the only configured project")
        parser.add_argument("--shadow", action="store_true",
                            help="phase 3a: decisions only (required)")
        parser.add_argument("--mode", default="", choices=["shadow", "smoke-only", "observe"],
                            help="shadow (default), smoke-only, or observe (read-only self-service coverage)")
        parser.add_argument("--poll", type=float, default=None)
        parser.add_argument("--rules", default="",
                            help="refused: the rules come from the project config")
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--stop", default="", metavar="ID",
                            help="stop one daemon through its job-scoped STOP file")
        parser.add_argument("--dry-run", action="store_true")
        args = parser.parse_args(rest)
        if not args.project and not (args.status or args.stop):
            print("wakey: --project is required to start or dry-run a daemon", file=sys.stderr)
            return 2
        if args.status:
            try:
                print(remote_mod.daemon_status_remote(args.remote))
            except remote_mod.RemoteError as err:
                print(f"wakey: {err}", file=sys.stderr)
                return 1
            return 0
        if args.stop:
            try:
                path = remote_mod.stop_daemon(args.remote, args.stop)
            except remote_mod.RemoteError as err:
                print(f"wakey: {err}", file=sys.stderr)
                return 1
            print(f"stop flag: {path}")
            return 0
        mode = args.mode or ("shadow" if args.shadow else "")
        if args.dry_run:
            plan = remote_mod.daemon_dry_run(args.remote, project=args.project,
                                             shadow=(mode == "shadow"), poll=args.poll,
                                             mode=mode)
            print("server argv:")
            print("  " + " ".join(shlex_mod.quote(str(part))
                                 for part in [plan["python"], plan["pyz"], *plan["args"]]))
            print("environment: WAKEY_SERVER=1 WAKEY_HOME=%s WAKEY_DIR=%s"
                  % (plan["home"], plan["dir"]))
            print(f"log: {plan['log']}")
            print("ssh argv:")
            print(f"  {remote_mod.ssh_argv(remote_mod.get(args.remote)) + [plan['script']]!r}")
            return 0
        if not mode:
            print("daemon: pass --shadow, or --mode smoke-only or --mode observe",
                  file=sys.stderr)
            return 3
        try:
            info = remote_mod.start_daemon(args.remote, project=args.project,
                                           shadow=(mode == "shadow"), poll=args.poll,
                                           mode=mode)
        except remote_mod.RemoteError as err:
            print(f"wakey: {err}", file=sys.stderr)
            return 1
        print(f"daemon: {info['job_id']}")
        print(f"log: {info['log']}")
        return 0
    if action == "monitor":
        parser = argparse.ArgumentParser(prog="wakey remote monitor")
        parser.add_argument("remote")
        parser.add_argument("--name-regex", default="",
                            help="required to start a monitor; not needed with --status/--finalize")
        parser.add_argument("--exclude", action="append", default=[])
        parser.add_argument("--empty-min", type=float, default=10.0)
        parser.add_argument("--stall-min", type=float, default=30.0)
        parser.add_argument("--poll", type=float, default=60.0)
        parser.add_argument("--target", default="",
                            help="required to start a monitor (usage: action then host); "
                                 "not needed with --status/--finalize")
        parser.add_argument("--project", default="")
        parser.add_argument("--rules", default="",
                            help="local rules JSON to upload and use (state/rules/<project>.json)")
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--finalize", default="", metavar="ID",
                            help="mark a stale monitor meta stopped (process already gone)")
        parser.add_argument("--dry-run", action="store_true")
        args = parser.parse_args(rest)
        if args.finalize:
            try:
                print(remote_mod.finalize_monitor(args.remote, args.finalize))
            except remote_mod.RemoteError as err:
                print(f"wakey: {err}", file=sys.stderr)
                return 1
            return 0
        if args.status:
            try:
                print(remote_mod.monitor_status_remote(args.remote))
            except remote_mod.RemoteError as err:
                print(f"wakey: {err}", file=sys.stderr)
                return 1
            return 0
        if args.dry_run:
            import shlex as shlex_mod

            plan = remote_mod.monitor_dry_run(
                args.remote, name_regex=args.name_regex, exclude=args.exclude,
                empty_min=args.empty_min, stall_min=args.stall_min, poll=args.poll,
                target=args.target, project=args.project, rules_path=args.rules)
            if plan["rules_upload"]:
                print("rules upload argv:")
                print(f"  {remote_mod.ssh_argv(remote_mod.get(args.remote)) + [plan['rules_upload']]!r}")
                print(f"rules path: {plan['rules_path']}")
            print("server argv:")
            print("  " + " ".join(shlex_mod.quote(str(part))
                                 for part in [plan["python"], plan["pyz"], *plan["args"]]))
            print("environment: WAKEY_SERVER=1 WAKEY_HOME=%s WAKEY_DIR=%s"
                  % (plan["home"], plan["dir"]))
            print("ssh argv:")
            print(f"  {remote_mod.ssh_argv(remote_mod.get(args.remote)) + [plan['script']]!r}")
            return 0
        if not args.name_regex or not args.target:
            parser.error("--name-regex and --target are required to start a monitor")
        try:
            info = remote_mod.start_monitor(
                args.remote, name_regex=args.name_regex, exclude=args.exclude,
                empty_min=args.empty_min, stall_min=args.stall_min, poll=args.poll,
                target=args.target, project=args.project, rules_path=args.rules)
        except remote_mod.RemoteError as err:
            print(f"wakey: {err}", file=sys.stderr)
            return 1
        print(f"monitor: {info['job_id']}")
        print(f"  remote: {info['remote']}")
        print(f"  log: {info['log']}")
        return 0
    if action == "stream":
        parser = argparse.ArgumentParser(prog="wakey remote stream")
        parser.add_argument("remote")
        parser.add_argument("--after", type=int, default=0)
        parser.add_argument("--keepalive", type=float, default=15.0)
        args = parser.parse_args(rest)
        return remote_mod.stream_foreground(args.remote, args.after, args.keepalive)
    print(f"unknown remote action: {action}", file=sys.stderr)
    return 2


def cmd_pin(argv: list[str]) -> int:
    """Pin a project's wakes to one dsh session (read by the plugin at delivery)."""
    parser = argparse.ArgumentParser(prog="wakey pin")
    parser.add_argument("project", nargs="?")
    parser.add_argument("session", nargs="?")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="save without liveness/cwd validation (never the WakeyWakey session)")
    args = parser.parse_args(argv)
    path = state.home() / pinning.REGISTRATIONS_FILE
    try:
        routes = pinning.effective_routes(state.home())
    except (OSError, ValueError) as err:
        print(f"wakey: cannot read {path}: {err}", file=sys.stderr)
        return 2
    if args.list or (not args.project and not args.remove):
        for project, entry in sorted(routes.items()):
            print(f"{project}: {entry['session']}"
                  + (" (forced)" if entry.get("force") else ""))
        print(f"pins file: {path}")
        return 0
    if args.remove:
        if not args.project:
            print("wakey: pin --remove needs PROJECT", file=sys.stderr)
            return 2
        try:
            info = pinning.remove_route(args.project)
        except OSError as err:
            print(f"wakey: cannot write {path}: {err}", file=sys.stderr)
            return 2
        print(f"unpinned {args.project}" if info["removed"] else f"not pinned: {args.project}")
        print(f"pins file: {path}")
        return 0
    if not args.session:
        print("wakey: pin needs PROJECT SESSION (or --remove PROJECT / --list)",
              file=sys.stderr)
        return 2
    try:
        info = pinning.pin(args.project, args.session, force=args.force)
    except pinning.RegistrationError as err:
        print(f"wakey: refused to pin {args.project} -> {args.session}: {err}",
              file=sys.stderr)
        if not args.force:
            print("wakey: --force skips liveness/cwd checks, but never allows pinning "
                  "the WakeyWakey session for another project", file=sys.stderr)
        return 1
    print(f"pinned {args.project} -> {args.session}" + (" (forced)" if args.force else ""))
    print(info["reason"])
    print(f"pins file: {path}")
    print(f"session file: {info['file']}")
    return 0


def cmd_register(argv: list[str]) -> int:
    """Register this session for a project in the project's own workspace."""
    parser = argparse.ArgumentParser(prog="wakey register")
    parser.add_argument("--project", required=True, help="project to receive wakes for")
    parser.add_argument("--session", help="session id (default: DSH_SESSION_ID)")
    args = parser.parse_args(argv)
    try:
        info = pinning.register(args.project, args.session)
    except pinning.RegistrationError as err:
        print(f"wakey: refused to register {args.project}: {err}", file=sys.stderr)
        return 1
    print(f"registered {info['project']} -> {info['session']}")
    print(f"workspace: {info['workspace']}")
    print(f"session file: {info['file']}")
    print(f"registration index: {info['index']}")
    if info["replaced"] and info["replaced"] != info["session"]:
        print(f"notified replaced session {info['replaced']} (seq {info['notice_seq']})")
    return 0


def cmd_up(argv: list[str]) -> int:
    """Project-agent entry point: make coverage ready, or print the exact blocker."""
    from wakey import selfservice

    parser = argparse.ArgumentParser(prog="wakey up")
    parser.add_argument("--project", required=True,
                        help="project whose wakey.project.json is in this workspace")
    args = parser.parse_args(argv)
    try:
        line = selfservice.up(args.project)
    except (selfservice.SelfServiceError, OSError) as err:
        print("not ready: " + " ".join(str(err).split()), file=sys.stderr)
        return 1
    print(line)
    print("policy: " + wake_policy.describe(_effective_wake_policy(args.project)))
    return 0


def _effective_wake_policy(project: str) -> dict[str, Any]:
    """Read the policy exactly as the plugin will apply it at delivery."""
    name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in project) or "_default"
    path = state.home() / "projects" / f"{name}.json"
    try:
        data = read_json(path, {}) or {}
    except (OSError, ValueError):
        data = {}
    return wake_policy.effective(data)


def cmd_family(argv: list[str]) -> int:
    """Add (or update) a project-owned job family and hot-apply it."""
    from wakey import selfservice

    usage = ("usage: wakey family add --project P --match PREFIX "
             "[--steps N] [--expect-min M] [--progress-at F] [--progress-regex R]")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage)
        return 0
    action, rest = argv[0], argv[1:]
    if action != "add":
        print(f"unknown family action: {action}\n{usage}", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="wakey family add")
    parser.add_argument("--project", required=True)
    parser.add_argument("--match", required=True,
                        help="literal prefix of the job name after da_ (regex is escaped)")
    parser.add_argument("--steps", type=int, default=None,
                        help="total progress steps for this family")
    parser.add_argument("--expect-min", type=float, default=None,
                        help="expected wall minutes; timeout defaults to twice this")
    parser.add_argument("--progress-at", type=float, default=None,
                        help="fraction in (0,1], e.g. 0.1 for a 10%% progress wake; omit=off")
    parser.add_argument("--progress-regex", default=None,
                        help="optional named-group regex for this family's progress lines")
    args = parser.parse_args(rest)
    try:
        if args.steps is not None and args.steps <= 0:
            raise selfservice.FamilyError("--steps must be a positive integer")
        if args.expect_min is not None and args.expect_min <= 0:
            raise selfservice.FamilyError("--expect-min must be positive")
        if args.progress_at is not None and not 0.0 <= args.progress_at <= 1.0:
            raise selfservice.FamilyError("--progress-at must be a fraction in [0, 1]")
        line = selfservice.family_add(
            args.project, args.match, steps=args.steps, expect_min=args.expect_min,
            progress_at=args.progress_at, progress_regex=args.progress_regex)
    except (selfservice.SelfServiceError, OSError) as err:
        print("wakey family: " + " ".join(str(err).split()), file=sys.stderr)
        return 1
    print(line)
    return 0


def cmd_held(argv: list[str]) -> int:
    """List the successes the plugin is holding for a project (read-only)."""
    parser = argparse.ArgumentParser(prog="wakey held")
    parser.add_argument("project", nargs="?")
    args = parser.parse_args(argv)
    path = state.home() / "wakey-plugin-state.json"
    try:
        data = read_json(path, {}) or {}
    except (OSError, ValueError) as err:
        print(f"wakey: cannot read {path}: {err}", file=sys.stderr)
        return 2
    held = data.get("held") if isinstance(data, dict) else None
    if not isinstance(held, dict):
        held = {}
    projects = [args.project] if args.project else sorted(held)
    for project in projects:
        rows = held.get(project)
        rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        print(f"{project}: {len(rows)} held success(es)")
        for row in rows:
            ts = row.get("ts")
            when = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts) / 1000.0))
                    if isinstance(ts, (int, float)) else "")
            line = str(row.get("line") or "").strip()
            print(f"  {row.get('job', '?')}#{row.get('seq', '?')} {row.get('label', '')} {when}"
                  f"{': ' + line if line else ''}")
    if not projects:
        print("no held successes")
    print(f"plugin state: {path}")
    return 0


def cmd_health(argv: list[str]) -> int:
    """Print one local health line: OK, or PROBLEM and the observed metrics."""
    parser = argparse.ArgumentParser(prog="wakey health")
    parser.parse_args(argv)
    from wakey import health as health_mod

    try:
        report = health_mod.assess_home(state.home())
    except (OSError, ValueError) as err:
        print(f"PROBLEM cannot read plugin health state: {_one_line(str(err))}")
        return 1
    print(report.line())
    return 0 if report.ok else 1


def cmd_policy(argv: list[str]) -> int:
    """Show or set a project's wake policy (read by the plugin at delivery)."""
    parser = argparse.ArgumentParser(prog="wakey policy")
    parser.add_argument("project")
    parser.add_argument("--successes", choices=["hold", "wake"])
    parser.add_argument("--max-hold-min", type=float, default=None)
    args = parser.parse_args(argv)
    name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in args.project) or "_default"
    path = state.home() / "projects" / f"{name}.json"
    try:
        data = read_json(path, {}) or {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    policy = data.get("wake_policy")
    policy = dict(policy) if isinstance(policy, dict) else {}
    changed = False
    if args.successes is not None:
        policy["successes"] = args.successes
        changed = True
    if args.max_hold_min is not None:
        if args.max_hold_min <= 0:
            print("wakey: --max-hold-min must be > 0", file=sys.stderr)
            return 2
        policy["max_hold_min"] = args.max_hold_min
        changed = True
    if changed:
        data["wake_policy"] = policy
        write_json(path, data)
    effective = wake_policy.effective({"wake_policy": policy})
    print(f"{args.project}: {wake_policy.describe(effective)}")
    print(f"project config: {path}")
    return 0


HELP = """usage: wakey <command> [options]

  run   [--name N] [--stall-min M] [--timeout S] [--expect GLOB ...] -- CMD
                                                          detached supervisor
  run   --cmd-file F                                    CMD from a JSON list / one argv per line
  run   --expect 'out/*.json'                            the digest reports present/missing
  watch --pid P --log FILE [--stall-min M] [--timeout S] [--expect GLOB]  watch a process
  watch --container NAME [--name N] [--timeout S]         watch a docker container
  digest JOB_ID                                           print one digest
  jobs                                                    list jobs
  journal JOB [--tail N]                                  one job's journal
  journal --index [--tail N]                              one line per wake
  event add --job J --rule R [--target T] [--digest TEXT]   append a late stream event
  redeliver --session S [--remote HOST] SEQ...            resend stream events once to a session
  kill JOB_ID                                             stop a running job's worker
  reap                                                    recover lost/missed jobs
  stream --after N [--once] [--keepalive S]               follow the event stream
  remote run <HOST> [--name N] [--cmd-file F] [--expect GLOB] -- CMD  launch on the server
  remote watch <HOST> --container NAME                    watch a server container
  remote watch <HOST> --cmd-file F                        watch with server argv from F
  remote stream <HOST> --after N                          follow a server's stream
  remote monitor <HOST> --name-regex R --target T        start a project monitor on the server
  remote monitor <HOST> ... [--rules F]                  with a rules file (uploaded first)
  remote monitor <HOST> --status                         monitor status on the server
  remote monitor <HOST> --finalize ID                    mark a stale monitor meta stopped
  remote monitor <HOST> ... --dry-run                    print the exact launch argv
  remote list                                            configured remotes
  monitor --id ID --name-regex R --target T [--rules F]   project monitor (server side)
  daemon run --project P [--shadow | --mode smoke-only|observe] [--poll S]  project daemon (server side)
  daemon run --project P --shadow --once                  one tick, print the decisions
  daemon status [--project P]                             daemon heartbeats and age
  remote daemon <HOST> --project P --shadow [--dry-run]    start a shadow daemon on the server
  remote daemon <HOST> --project P --mode smoke-only|observe  start a smoke-only or observe daemon
  remote daemon <HOST> --status                            daemon heartbeats on the server (no --project)
  project init [--project N] [--remote HOST] [--images T] per-project wakey.project.json
  project show|validate [FILE]                             print / check a project file
  submit --cmd-file F [--chain C] [--after JOB_ID]        queue a job on the server
  submit --dry-run --cmd-file F                           preflight only, print the argv
  submit --cmd-file F --expect "eval qf on 1e4" --expect-min 300   one checkpoint at 25%
  status [--project P] [JOB_ID] [--json]                  queue and job status
  cancel JOB_ID [--reason TEXT]                           cancel a job (CANCEL flag)
  queue list|pause|resume [--project P]                   queue state
  queue add --file F                                      server side: add one envelope
  remote status <HOST> [JOB_ID] [--json]                   queue status on the server
  remote cancel <HOST> JOB_ID [--reason TEXT]              cancel a server job
  remote queue list|pause|resume <HOST>                    server queue state
  hook stop --wait S --remote HOST --consumer C [--format copilot|exit2]  Stop hook body
  pin PROJECT SESSION [--force] | pin --remove PROJECT | pin --list   pin a project's wakes to one live dsh session in its workspace
  register --project PROJECT                               register this live session in the project workspace
  up --project PROJECT                                    self-service: validate/push config, ensure observer, register, confirm stream
  family add --project P --match PREFIX [--steps N] [--expect-min M] [--progress-at F]  add a job family and hot-apply it
  held [PROJECT]                                          held successes in the plugin state
  health                                                  one-line daemon/stream/pin/queue health from plugin telemetry
  policy PROJECT [--successes hold|wake] [--max-hold-min N]  per-project wake policy
  playbook validate <file>                                check a playbook file
  playbook dry-run <file> [--sample RULE]                 render one sample wake
  playbook dry-run <file> --event JSON [--attempt N] [--total-attempts N]
  mcp [--remote HOST --consumer C]                        MCP stdio server
  install [--dry-run] [--profile DIR]                     add the MCP row + plugin bundle
  install --remote HOST [--dry-run] [--upload-only]        install on an ssh server
  uninstall [--dry-run] [--profile DIR]                   remove the MCP row + plugin bundle
  uninstall --remote HOST [--dry-run]                     remove a server install
  doctor [--profile DIR]                                  check env, profile rows, paths, remotes
"""


def _utf8_stdio() -> None:
    """Console-free UTF-8 output: log tails and journal notes are not cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            continue


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    # A server process pins itself to wakey-<sha12>.pyz before doing any work, so
    # an upload that rewrites wakey.pyz cannot change the bytes it reads.  The
    # zipapp's generated __main__ only calls main(), so this is the one hook that
    # covers the daemon, the stream and every short command.
    try:
        from wakey import archives

        archives.reexec_from_copy()
    except (ImportError, OSError):
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP.strip())
        return 0
    if argv[0] in ("--version", "-V"):
        print(__version__)
        return 0
    command, rest = argv[0], argv[1:]
    table = {
        "run": cmd_run,
        "watch": cmd_watch,
        "stream": cmd_stream,
        "mcp": cmd_mcp,
        "monitor": cmd_monitor,
        "monitor-status": cmd_monitor_status,
        "daemon": cmd_daemon,
        "daemon-status": cmd_daemon_status,
        "project": cmd_project,
        "submit": cmd_submit,
        "status": cmd_status,
        "cancel": cmd_cancel,
        "queue": cmd_queue,
        "hook": cmd_hook,
        "pin": cmd_pin,
        "register": cmd_register,
        "up": cmd_up,
        "family": cmd_family,
        "held": cmd_held,
        "health": cmd_health,
        "policy": cmd_policy,
        "event": cmd_event,
        "redeliver": cmd_redeliver,
        "playbook": cmd_playbook,
        "_supervise": cmd_supervise,
        "digest": cmd_digest,
        "jobs": cmd_jobs,
        "journal": cmd_journal,
        "reap": cmd_reap,
        "kill": cmd_kill,
        "docker": cmd_docker,
        "remote": cmd_remote,
        "install": cmd_install,
        "uninstall": cmd_uninstall,
        "doctor": cmd_doctor,
    }
    handler = table.get(command)
    if handler is None:
        print(f"unknown command: {command}\n{HELP}", file=sys.stderr)
        return 2
    try:
        guard.enter()
        return handler(rest)
    except guard.Refused as exc:
        print(f"wakey: refused: {exc}", file=sys.stderr)
        return 3
