"""wakey command line."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from wakey import __version__, digest as digest_mod, mcp_server, reap, state, supervisor
from wakey.util import pid_state, terminate_pid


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
    args = parser.parse_args(options)
    if not command:
        parser.error("missing command after --")
    reap.reap_all()
    info = supervisor.start_job(command, name=args.name, stall_min=args.stall_min,
                                timeout_s=args.timeout)
    print(f"started {info['job_id']}" + (f" ({args.name})" if args.name else ""))
    print(f"  log: {info['log']}")
    print(f"  supervisor pid: {info['supervisor_pid']}")
    print("  events: wakey mcp -> wait_for_event")
    return 0


def cmd_watch(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="wakey watch")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--stall-min", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=0.0)
    args = parser.parse_args(argv)
    directory = supervisor.start_watch(args.pid, args.log, name=args.name,
                                       stall_min=args.stall_min, timeout_s=args.timeout)
    code = supervisor.supervise(directory)
    print(digest_mod.render_digest(digest_mod.build_digest(directory)))
    return code


def cmd_mcp(argv: list[str]) -> int:
    if argv:
        print("wakey mcp takes no arguments", file=sys.stderr)
        return 2
    return mcp_server.serve()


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
    if not directory.is_absolute():
        from wakey import state

        if directory.name == args.job_id and not directory.is_dir():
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
        print(f"lost {meta.get('id')} (no result from supervisor)")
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
    pid = meta.get("pid")
    if status not in ("starting", "running", "stalled"):
        print(f"job {args.job_id} is already {status or 'unknown'}; nothing to kill")
        return 0
    if not pid:
        print("job has no worker pid yet; try again in a moment", file=sys.stderr)
        return 1
    terminate_pid(int(pid))
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and pid_state(int(pid))[0]:
        time.sleep(0.1)
    alive = pid_state(int(pid))[0]
    if alive:
        print(f"worker pid {pid} of {args.job_id} is still alive", file=sys.stderr)
        return 1
    print(f"killed worker pid {pid} of {args.job_id}")
    print("  the supervisor records the exit and publishes the digest")
    return 0


HELP = """usage: wakey <command> [options]

  run   [--name N] [--stall-min M] [--timeout S] -- CMD   detached supervisor
  watch --pid P --log FILE [--stall-min M] [--timeout S]  watch an existing process
  digest JOB_ID                                           print one digest
  jobs                                                    list jobs
  kill JOB_ID                                             stop a running job's worker
  reap                                                    mark jobs whose supervisor died as lost
  mcp                                                     MCP stdio server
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
    if command == "run":
        return cmd_run(rest)
    if command == "watch":
        return cmd_watch(rest)
    if command == "mcp":
        return cmd_mcp(rest)
    if command == "_supervise":
        return cmd_supervise(rest)
    if command == "digest":
        return cmd_digest(rest)
    if command == "jobs":
        return cmd_jobs(rest)
    if command == "reap":
        return cmd_reap(rest)
    if command == "kill":
        return cmd_kill(rest)
    print(f"unknown command: {command}\n{HELP}", file=sys.stderr)
    return 2
