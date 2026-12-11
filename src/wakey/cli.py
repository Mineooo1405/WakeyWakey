"""wakey command line."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from wakey import (__version__, digest as digest_mod, guard, installer, mcp_server, reap,
                   state, stream as stream_mod, supervisor)
from wakey.util import pid_state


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
                                test=args.test)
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
                                       session=args.session)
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


def cmd_playbook(argv: list[str]) -> int:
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
                          "digest": "[wakey] early_error in da_grid_1e4_005: "
                                    "RuntimeError: shape [768] vs [1024]"})
        elif args.sample == "queue_empty":
            event.update({"rule": "queue_empty", "label": "queue_empty", "seq": 53,
                          "containers": [], "evidence": {"idle_min": 11.0},
                          "digest": "[wakey] queue_empty: no ^da_ container for 11 min "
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
    reap.reap_all()
    print(digest_mod.render_jobs())
    return 0


def cmd_reap(argv: list[str]) -> int:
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


def cmd_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey doctor")
    _profile_arg(parser)
    args = parser.parse_args(argv)
    code = installer.doctor(_profile_path(args.profile))
    from wakey import remote_install  # lazy
    failures = remote_install.doctor_remotes()
    return code or (1 if failures else 0)


def cmd_docker(argv: list[str]) -> int:
    """Guarded docker helpers for test containers (server side): run and rm."""
    from wakey import docker  # lazy: only the server runs containers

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
                                      cwd=args.cwd, test=args.test)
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
    if action == "monitor":
        parser = argparse.ArgumentParser(prog="wakey remote monitor")
        parser.add_argument("remote")
        parser.add_argument("--name-regex", default="")
        parser.add_argument("--exclude", action="append", default=[])
        parser.add_argument("--empty-min", type=float, default=10.0)
        parser.add_argument("--stall-min", type=float, default=30.0)
        parser.add_argument("--poll", type=float, default=60.0)
        parser.add_argument("--target", default="")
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


HELP = """usage: wakey <command> [options]

  run   [--name N] [--stall-min M] [--timeout S] [--cmd-file F] -- CMD
                                                          detached supervisor
  run   --cmd-file F                                    CMD from a JSON list / one argv per line
  watch --pid P --log FILE [--stall-min M] [--timeout S]  watch an existing process
  watch --container NAME [--name N] [--timeout S]         watch a docker container
  digest JOB_ID                                           print one digest
  jobs                                                    list jobs
  kill JOB_ID                                             stop a running job's worker
  reap                                                    recover lost/missed jobs
  stream --after N [--once] [--keepalive S]               follow the event stream
  remote run <HOST> [--name N] [--cmd-file F] -- CMD      launch on the server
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
  hook stop --wait S --remote HOST --consumer C [--format copilot|exit2]  Stop hook body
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


def main(argv: list[str] | None = None) -> int:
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
        "hook": cmd_hook,
        "playbook": cmd_playbook,
        "_supervise": cmd_supervise,
        "digest": cmd_digest,
        "jobs": cmd_jobs,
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
