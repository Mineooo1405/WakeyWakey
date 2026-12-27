#!/usr/bin/env python3
"""Small deterministic CPU-only worker for WakeyWakey mock scenarios.

Run inside an existing disposable container. It needs only the Python standard
library: it does not train, read a dataset, use the network or request a GPU.
The only optional file write is --artifact, which must name a mounted path.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def progress(step: int, total: int, loss: str, step_seconds: float, elapsed: float) -> None:
    print(
        f"WAKEY step={step} total={total} loss={loss} "
        f"step_s={step_seconds:.4f} elapsed={elapsed:.2f}",
        flush=True,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic CPU-only worker for the WakeyWakey mock matrix.",
    )
    parser.add_argument(
        "mode",
        choices=("ok", "too_fast", "progress", "exception", "exit137", "nan", "silent"),
        help="scenario to exercise",
    )
    parser.add_argument("--steps", type=int, default=8, help="number of progress lines (default 8)")
    parser.add_argument("--step-seconds", type=float, default=1.0,
                        help="seconds between progress lines (default 1)")
    parser.add_argument("--quiet-seconds", type=float, default=35.0,
                        help="silent mode: seconds without output (default 35)")
    parser.add_argument("--linger-seconds", type=float, default=1.0,
                        help="seconds after the final/NaN line before exit; also after --artifact")
    parser.add_argument("--artifact", default="",
                        help="optional file to write before a successful exit; mount must be writable")
    args = parser.parse_args(argv)
    if args.steps < 1:
        parser.error("--steps must be at least 1")
    if args.step_seconds < 0 or args.quiet_seconds < 0 or args.linger_seconds < 0:
        parser.error("durations must not be negative")
    return args


def kill_child_then_exit_137() -> int:
    """Run as PID 1, kill a child with SIGKILL, then report the parent's exit 137.

    Linux init ignores a signal it directs at itself, including SIGKILL.  The
    worker must therefore not try to kill its own PID; it kills a child and
    returns 137 so Docker reports a real non-zero exit without OOMKilled.
    """
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        child.kill()  # SIGKILL on POSIX: the child is not PID 1 and dies.
        child_status = child.wait()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    print(
        f"mock_exit137: child pid {child.pid} killed by SIGKILL "
        f"(status {child_status}); exiting parent with 137",
        flush=True,
    )
    if os.name == "posix" and child_status != -signal.SIGKILL:
        return 1
    return 137


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()

    if args.mode == "silent":
        print("mock_silent: start; this scenario prints nothing else until exit", flush=True)
        time.sleep(args.quiet_seconds)
        return 0

    if args.mode == "exception":
        print("mock_exception: this worker will fail after its linger", flush=True)
        if args.linger_seconds > 0:
            time.sleep(args.linger_seconds)
        raise RuntimeError("mock_exception: deliberate failure for WakeyWakey")

    if args.mode == "exit137":
        print("mock_exit137: PID 1 will kill a child, not itself", flush=True)
        return kill_child_then_exit_137()

    total = args.steps
    steps = 1 if args.mode == "too_fast" else args.steps
    step_seconds = 0.0 if args.mode == "too_fast" else args.step_seconds
    if args.mode == "progress":
        step_seconds = args.step_seconds if step_seconds > 0 else 5.0
        steps = args.steps if steps > 1 else 12

    for step in range(1, steps + 1):
        # Deterministic finite values: no randomness, tensor work or data access.
        loss = f"{1.0 - 0.05 * (step - 1):.2f}"
        if args.mode == "nan" and step == steps:
            loss = "nan"
        if step_seconds > 0 and step > 1:
            time.sleep(step_seconds)
        progress(step, total, loss, step_seconds, time.monotonic() - started)

    if args.mode == "nan":
        if args.linger_seconds > 0:
            time.sleep(args.linger_seconds)
        return 2

    if args.artifact:
        target = Path(args.artifact)
        with target.open("w", encoding="utf-8") as handle:
            handle.write("mock result ready\n")
            handle.flush()
            os.fsync(handle.fileno())
    if args.linger_seconds > 0:
        time.sleep(args.linger_seconds)
    return 0


if __name__ == "__main__":
    sys.exit(main())
