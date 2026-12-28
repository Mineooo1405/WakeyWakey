"""Build and render the short digest (a few hundred tokens)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time as _time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from wakey import artefacts as artefacts_mod
from wakey import events as events_mod
from wakey import state
from wakey.redact import redact

ENV_PREFIXES = ("HF_", "TRANSFORMERS_")
ENV_EXACT = ("CUDA_VISIBLE_DEVICES",)
TAIL_LINES = 20
LINE_MAX = 240
CMD_MAX = 300
UNFINISHED_STATUSES = ("starting", "running", "stalled")
MAX_ARTEFACT_ROWS = 10
WATCHER_PENDING_SHOWN = 10


def whitelisted_env(source: dict[str, str] | None = None) -> dict[str, str]:
    source = dict(os.environ) if source is None else source
    picked = {}
    for key, value in source.items():
        if key.startswith(ENV_PREFIXES) or key in ENV_EXACT:
            picked[key] = value
    return picked


def capture_env() -> dict[str, str]:
    return whitelisted_env()


def gpu_snapshot() -> list[str]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [exe, "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    rows = []
    for line in proc.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 5:
            rows.append(f"gpu{parts[0]} {parts[1]} {parts[2]}/{parts[3]} MiB util={parts[4]}%")
    return rows


def build_digest(directory: Path, with_gpu: bool = True) -> dict[str, Any]:
    directory = Path(directory)
    meta = state.load_meta(directory)
    spec = state.load_spec(directory)
    job_events = events_mod.read_all(directory)
    last = job_events[-1] if job_events else {}

    started = float(meta.get("started_at") or _time.time())
    ended = meta.get("ended_at")
    duration = (float(ended) - started) if ended else (_time.time() - started)

    argv = spec.get("argv") or []
    command = " ".join(str(part) for part in argv) if argv else str(meta.get("command") or "")
    status = str(meta.get("status") or "running")
    exit_code = meta.get("exit_code")
    label = str(meta.get("label") or last.get("label") or "")
    # A GPU line is noise for a plain failure: keep it for GPU-signalling labels
    # or when the job asked for GPUs explicitly, and never for unrelated jobs.
    job_env = spec.get("env") or {}
    want_gpu = bool(with_gpu) and (
        label in ("oom", "cuda_error")
        or bool(job_env.get("CUDA_VISIBLE_DEVICES"))
        or bool(os.environ.get("CUDA_VISIBLE_DEVICES"))
    )

    log = Path(str(spec["log"])) if spec.get("log") else state.log_path(directory)
    expect = spec.get("expect") or []
    return {
        "job": {
            "id": directory.name,
            "name": redact(str(spec.get("name") or meta.get("name") or "")),
            "command": redact(command)[:CMD_MAX],
            "cwd": str(spec.get("cwd") or meta.get("cwd") or ""),
        },
        "status": status,
        "exit_code": exit_code,
        "duration_s": round(max(0.0, duration), 1),
        "label": label,
        "error_line": redact(str(meta.get("error_line") or last.get("error_line") or "")),
        "hint": redact(str(meta.get("hint") or last.get("hint") or "")),
        "env": {key: redact(str(value))
                for key, value in whitelisted_env(spec.get("env") or {}).items()},
        "artefacts": artefacts_mod.check(expect, spec.get("cwd")),
        "gpu": gpu_snapshot() if want_gpu else [],
        "tail": [redact(line)[:LINE_MAX] for line in _log_tail(log)],
        "event_count": len(job_events),
        "pid": meta.get("pid"),
    }


def _log_tail(path: Path) -> list[str]:
    from wakey.util import tail_lines

    return tail_lines(path, TAIL_LINES)


def _fmt_evidence(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(_fmt_evidence(item) for item in value) or "(none)"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return redact(str(value))[:240]


ERROR_HINTS = re.compile(
    r"(traceback|error|exception|fail|nan|oom|killed|denied|refused|abort)", re.I)

# A failed container's cause is often far above the last 20 lines (a CUDA
# device-side assert, a config line printed before the traceback).  Scan a
# larger, byte-capped tail and pull out the two lines a reader needs.
KEY_SCAN_LINES = 500
KEY_SCAN_BYTES = 128 * 1024
CONTEXT_LINES = 3

_FIRST_ERROR_RE = re.compile(
    r"(\bassert\b|assertionerror|runtimeerror|valueerror|typeerror|keyerror|"
    r"indexerror|attributeerror|importerror|modulenotfounderror|notimplementederror|"
    r"overflowerror|zerodivisionerror|memoryerror|oserror|filenotfounderror|"
    r"cuda error|device-side assert|out of memory|size mismatch|shape mismatch|"
    r"\berror:|\bexception\b|not found|no such file|\bkilled\b)", re.I)

_EXCEPTION_RE = re.compile(
    r"(\b\w*(?:Error|Exception)\b|device-side assert|out of memory|\bkilled\b|"
    r"^\s*assert\b)", re.I)

# Failure classifier for a dead container, computed on the scanned key lines.
# Playbooks match on these labels, never on the rule name; anything unlisted is
# report-only.  Order matters: the first pattern that hits wins.
FAILURE_LABELS = ("import_error", "missing_file", "hf_offline_cache_miss", "oom",
                  "oom_killed", "killed", "cuda_error", "shape_mismatch", "nan_loss",
                  "exception", "unknown_failure")
FAILURE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("oom", re.compile(r"(cuda out of memory|outofmemoryerror|\bout of memory\b|"
                       r"memoryerror)", re.I)),
    ("killed", re.compile(r"\bkilled\b", re.I)),
    ("hf_offline_cache_miss", re.compile(
        r"(localentrynotfounderror|offline mode is enabled|hf_hub_offline|"
        r"(huggingface|couldn'?t connect|could not connect).*(offline|cache|connect))", re.I)),
    ("import_error", re.compile(r"(modulenotfounderror|importerror|no module named)", re.I)),
    ("missing_file", re.compile(r"(filenotfounderror|no such file or directory|"
                                r"does not exist)", re.I)),
    ("cuda_error", re.compile(r"(device-side assert|cudaerror|cuda error|"
                              r"illegal memory access|nccl|cublas)", re.I)),
    ("shape_mismatch", re.compile(r"(size mismatch|shape mismatch|"
                                  r"shape \[[^\]]*\] vs \[[^\]]*\]|expected .{0,80} got|"
                                  r"must match the size|mat1 and mat2)", re.I)),
    ("nan_loss", re.compile(r"(loss\b[^\n]{0,40}\bnan\b|\bnan\b[^\n]{0,20}loss|"
                            r"loss became nan|loss is nan)", re.I)),
    ("exception", re.compile(r"(traceback|\b\w*(?:error|exception)\b)", re.I)),
]


def classify_failure(lines: list[Any] | None) -> str:
    """One label for a failed run, from the lines the digest already scanned."""
    text = "\n".join(str(line) for line in (lines or []) if str(line).strip())
    if not text:
        return "unknown_failure"
    for label, pattern in FAILURE_PATTERNS:
        if pattern.search(text):
            return label
    return "unknown_failure"



def failure_label(exit_code: Any, lines: list[Any] | None, *,
                  oom_killed: bool = False) -> str:
    """Label for a finished run; a clean exit is ``completed`` and is never classified.

    Only a non-zero (or unknown) exit may carry a failure label: an exit-0 log
    can still contain an old traceback or a warning, and labelling a successful
    job as a failure woke the user with a wrong label on 2026-12-12.
    """
    try:
        code = int(str(exit_code).strip()) if exit_code is not None else None
    except (TypeError, ValueError):
        code = None
    if code == 0:
        return "completed"
    if oom_killed:
        return "oom_killed"
    label = classify_failure(lines)
    if label == "unknown_failure" and code == 137:
        # 128 + SIGKILL.  Docker's OOMKilled flag is the only evidence that
        # separates an OOM kill from any other SIGKILL; without it say killed.
        return "killed"
    if code is None and label == "unknown_failure":
        # No exit code and no failure pattern: the outcome is unknown, not a
        # failure.  ``unknown_failure`` would tell the agent (and playbooks) a
        # job failed when nothing recorded that it did (es750c_s0/s2, 2026-12-14).
        return "unknown"
    return label


_PATTERN_PREFIX_RE = re.compile(r"^\^(?:\(\?:)?([A-Za-z0-9_.-]+)")


def pattern_label(pattern: Any) -> str:
    """A regex as the short glob a person reads (``^(?:da_[...]+)$`` -> ``da_*``)."""
    text = str(pattern or "").strip()
    if not text:
        return "matching"
    match = _PATTERN_PREFIX_RE.match(text)
    if not match:
        return text
    return match.group(1) + "*"


def _minutes(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number - round(number)) < 0.05:
        return f"{int(round(number))}"
    return f"{number:.1f}"


def clip_lines(lines: list[Any], max_bytes: int = KEY_SCAN_BYTES) -> list[str]:
    """Keep the newest lines that fit in ``max_bytes`` (from the end backwards)."""
    kept: list[str] = []
    total = 0
    for line in reversed([str(item) for item in lines or []]):
        size = len(line.encode("utf-8", "replace")) + 1
        if kept and total + size > max_bytes:
            break
        kept.append(line)
        total += size
    kept.reverse()
    return kept


def key_line_report(lines: list[Any] | None, limit: int = KEY_SCAN_LINES) -> dict[str, Any]:
    """First error-like line with its context, and the final exception line."""
    scan = [str(line) for line in (lines or []) if str(line).strip()][-limit:]
    first_index = next((index for index, line in enumerate(scan)
                        if _FIRST_ERROR_RE.search(line)), None)
    final_index = next((index for index in range(len(scan) - 1, -1, -1)
                        if _EXCEPTION_RE.search(scan[index])), None)
    report: dict[str, Any] = {"scanned": len(scan), "first": "", "final": "",
                              "from_end": None, "context": []}
    if first_index is not None:
        report["first"] = scan[first_index]
        report["from_end"] = len(scan) - first_index - 1
        report["context"] = scan[max(0, first_index - CONTEXT_LINES):first_index]
    if final_index is not None:
        report["final"] = scan[final_index]
    return report


def _one_line(value: Any, limit: int = 240) -> str:
    text = " ".join(redact(str(value or "")).split())
    return text[:limit]


def _last_error_line(lines: list[Any] | None) -> str:
    cleaned = [_one_line(line) for line in (lines or []) if str(line or "").strip()]
    for line in reversed(cleaned):
        if ERROR_HINTS.search(line):
            return line
    return cleaned[-1] if cleaned else ""


def _key_line_block(lines: list[Any] | None) -> list[str]:
    """First error with 3 lines of context, then the final exception line."""
    report = key_line_report(lines)
    if not report["scanned"]:
        return []
    out = [f"key lines (last {report['scanned']} lines):"]
    if not report["first"]:
        out.append("  no error-like line in the scan")
    else:
        out.append(f"  first error {report['from_end']} lines from the end:")
        out.extend("    " + redact(str(line))[:LINE_MAX] for line in report["context"])
        out.append("    >> " + redact(str(report["first"]))[:LINE_MAX])
    if report["final"]:
        out.append("  final exception: " + redact(str(report["final"]))[:LINE_MAX])
    elif report["first"]:
        out.append("  final exception: (none)")
    return out


def _parse_iso_ts(value: Any) -> float | None:
    """Epoch seconds from an ISO timestamp docker prints (``Z`` or ``+00:00``)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _evidence_duration_s(evidence: dict[str, Any]) -> float | None:
    """Wall time of the run: the status table's duration first, else the two stamps."""
    raw = evidence.get("duration_s")
    try:
        if raw not in (None, ""):
            return float(raw)
    except (TypeError, ValueError):
        pass
    started = _parse_iso_ts(evidence.get("started_at"))
    finished = _parse_iso_ts(evidence.get("finished_at"))
    if started is None or finished is None:
        return None
    return max(0.0, finished - started)


def _pace_note(evidence: dict[str, Any]) -> str:
    """A completed run far shorter than its family expects is usually the wrong arm.

    es750_s0–s2 (2026-12-14) ran the query-only arm in 138 s and reported exit 0;
    nothing in the wake said the job had not done what its name promised.
    """
    if str(evidence.get("status") or "") == "removed":
        return ""
    try:
        exit_code = int(evidence.get("exit_code"))
    except (TypeError, ValueError):
        return ""
    if exit_code != 0:
        return ""
    try:
        expect_min = float(evidence.get("expect_min") or 0.0)
    except (TypeError, ValueError):
        return ""
    duration = _evidence_duration_s(evidence)
    if expect_min <= 0 or duration is None or duration >= 0.1 * expect_min * 60:
        return ""
    return (f"[wakey] finished in {int(round(duration / 60))} min, "
            f"expected ~{int(round(expect_min))} min: check the job ran what was intended")


def _monitor_headline(event: dict[str, Any]) -> str:
    """First digest line: the rule and the numbers/lines that matter, at a glance."""
    rule = str(event.get("rule") or event.get("label") or "?")
    evidence = event.get("evidence") or {}
    containers = [str(c) for c in (event.get("containers") or []) if c]
    container = str(evidence.get("container") or (containers[0] if containers else ""))
    if rule == "early_error":
        matches = evidence.get("matches") or event.get("log_tail") or []
        line = _one_line(matches[-1]) if matches else _one_line(evidence.get("pattern"))
        return f"[wakey] early_error in {container or '?'}: {line or '(no line)'}"
    if rule == "launch_failed":
        error = _one_line(evidence.get("error") or event.get("label") or "(no docker error)")
        return f"[wakey] launch_failed {container or '?'}: {error}"
    if rule == "container_exited":
        label = str(event.get("label") or "")
        tag = f" [{label}]" if label and label != rule else ""
        correction = ""
        if evidence.get("correction"):
            correction = f" (correction of #{evidence.get('correction_of')})"
        if str(evidence.get("status") or "") == "removed" and evidence.get("exit_code") is None:
            return (f"[wakey] container_exited {container} (container removed)"
                    f"{tag}{correction}")
        exit_code = evidence.get("exit_code")
        suffix = ""
        try:
            early_count = int(evidence.get("early_error_matches") or 0)
        except (TypeError, ValueError):
            early_count = 0
        if early_count:
            suffix = f"; early_error matched {early_count} times"
        if exit_code in (0, "0"):
            # A clean exit has no error line: do not quote a trailing warning at it.
            return (f"[wakey] container_exited {container} exit=0 (completed)"
                    f"{suffix}{correction}")
        report = key_line_report(event.get("log_scan") or event.get("log_tail") or [])
        line = (report["final"] or _last_error_line(event.get("log_tail") or [])
                or _one_line(evidence.get("note")))
        line = _one_line(line) if line else ""
        head = (f"[wakey] container_exited {container} "
                f"exit={exit_code if exit_code is not None else '?'}{tag}")
        return (f"{head}: {line}{suffix}{correction}" if line
                else f"{head}{suffix}{correction}")
    if rule == "queue_empty":
        regex = event.get("name_regex") or "matching"
        idle = _minutes(event.get("idle_min", evidence.get("empty_min")))
        drained = " (watcher drained)" if event.get("drained") else ""
        return f"[wakey] queue_empty: no {pattern_label(regex)} container for {idle} min{drained}"
    if rule == "stall":
        idle = evidence.get("idle_min", event.get("idle_min"))
        return f"[wakey] stall {container or '?'}: gpus at 0% for {idle} min, no new log line"
    if rule == "log_silent":
        idle = evidence.get("idle_min", event.get("idle_min"))
        return f"[wakey] log_silent {container or '?'}: no new log line for {idle} min"
    if rule == "eta_exceeded":
        return (f"[wakey] eta_exceeded {container or '?'}: running "
                f"{evidence.get('running_min')} min (limit {evidence.get('limit_min')} min)")
    if rule == "watcher_dead":
        plan_jobs = evidence.get("plan_jobs") or []
        if evidence.get("heartbeat_at") and plan_jobs:
            watcher = _one_line(evidence.get("watcher") or "?", 60)
            head = (f"[wakey] watcher_dead: {watcher}: dead since "
                    f"{evidence.get('heartbeat_at')}")
            if evidence.get("dead_before_started"):
                head += " (before this daemon started)"
            if "pending_jobs" in evidence or "pending_count" in evidence:
                # New events carry a snapshot of the pending plan jobs only:
                # the first WATCHER_PENDING_SHOWN names plus the full count.
                pending = [job for job in (evidence.get("pending_jobs") or [])
                           if str(job)]
                try:
                    total = max(0, int(evidence.get("pending_count", len(pending))))
                except (TypeError, ValueError):
                    total = len(pending)
                shown = pending[:WATCHER_PENDING_SHOWN]
                if total == 0:
                    head += f"; no pending jobs ({len(plan_jobs)} in plan)"
                elif not shown:
                    head += f"; {total} pending"
                else:
                    names = " ".join(_one_line(job, 60) for job in shown)
                    if total > len(shown):
                        head += (f"; {len(shown)} of {total} pending: {names}"
                                 f" (+{total - len(shown)} more)")
                    else:
                        head += f"; {total} pending: {names}"
            else:
                # Older persisted events only carry the whole plan.
                jobs = " ".join(_one_line(job, 60) for job in plan_jobs[:12])
                head += f"; plan still lists {jobs}"
            last = evidence.get("last_job") or {}
            if last:
                head += (f"; last job {_one_line(str(last.get('job') or '?'), 60)} "
                         f"exit {last.get('exit_code')}")
            return head
        pid_file = evidence.get("pid_file") or "?"
        age = evidence.get("heartbeat_age_min")
        tail = f", heartbeat {age} min old" if age is not None else ", no heartbeat"
        return f"[wakey] watcher_dead: {pid_file} pid {evidence.get('pid')} gone{tail}"
    if rule == "disk_low":
        return (f"[wakey] disk_low {evidence.get('path')}: {evidence.get('free_gb')} GB free "
                f"(< {evidence.get('min_free_gb')} GB)")
    if rule == "oom_killed":
        return f"[wakey] oom_killed {container or '?'}"
    if rule == "restarting":
        return f"[wakey] restarting {container or '?'}"
    if rule == "results_ready":
        globs = ", ".join(_one_line(g, 80) for g in (evidence.get("globs") or []))
        return f"[wakey] results_ready: {evidence.get('count')} new file(s) under {globs}"
    if rule in ("progress_check", "checkpoint"):  # old persisted events still render
        data = evidence or {}
        job = _one_line(data.get("job") or event.get("job_name") or "", 60)
        if str(event.get("label") or "") == "nan_loss":
            return (f"[wakey] nan_loss {job or '?'} at step {data.get('step')}: "
                    f"loss is {data.get('loss')}")
        percent = data.get("percent")
        share = (f"{percent:.0f}%" if isinstance(percent, (int, float))
                 else "progress unknown")
        steps = ""
        if data.get("total_steps"):
            steps = f" ({int(data.get('step') or 0)}/{int(data.get('total_steps'))} steps)"
        loss = ""
        if data.get("loss") is not None:
            loss = f", loss {data.get('loss')}"
            if data.get("loss_trend") and data.get("loss_trend") != "unknown":
                loss += f" ({data.get('loss_trend')})"
        eta = ""
        if isinstance(data.get("eta_s"), (int, float)):
            # A schedule position gives the training ETA only; two corpus encodes
            # and the evaluation come after it, so the job estimate is separate.
            label = "train ETA" if data.get("percent_source") == "steps" else "ETA"
            eta = f", {label} {_minutes(float(data['eta_s']) / 60.0)} min"
        estimate = ""
        expect = data.get("expect_min")
        if isinstance(expect, (int, float)) and float(expect) > 0:
            estimate = f", job estimate ~{_minutes(float(expect))} min"
        source = ""
        if data.get("percent_source") == "clock":
            source = " [from expect_min]"
        return (f"[wakey] progress_check {job or '?'}: {share}{steps}{loss}{eta}"
                f"{estimate}{source}")
    return f"[wakey] {rule}: {_one_line(event.get('label') or '')}".rstrip()


def render_monitor_event(event: dict[str, Any]) -> str:
    """Digest for a project-monitor event: the rule and evidence, essentials first.

    Line 1 is the wake itself (rule, container, the matched or last error line);
    monitor id, project and target follow on line 2.
    """
    monitor_id = event.get("monitor_id") or event.get("job_id") or "?"
    rule = event.get("rule") or event.get("label") or "?"
    job_name = event.get("job_name") or ""
    label = str(event.get("label") or "")
    kind = f"rule: {rule}"
    if label and label != rule:
        kind += f"  failure: {label}"
    lines = [_monitor_headline(event),
             f"monitor: {monitor_id}  {kind}"
             f"  project: {event.get('project') or '-'}"
             f"  target: {event.get('target') or '?'}"]
    pace = _pace_note(event.get("evidence") or {})
    if pace:
        lines.append(pace)
    if job_name:
        lines.append(f"job: {_one_line(job_name, 120)}")
    if event.get("log"):
        lines.append(f"log: {_one_line(event['log'], 240)}")
    if event.get("source"):
        lines.append(f"source: {_one_line(event['source'], 200)}")
    headline_used_idle = rule in ("queue_empty", "stall", "log_silent", "eta_exceeded")
    if event.get("idle_min") is not None and not headline_used_idle:
        lines.append(f"idle: {event.get('idle_min')} min")
    containers = event.get("containers") or []
    lines.append("containers: " + (", ".join(str(c) for c in containers)
                                   if containers else "(none running)"))
    gpus = event.get("gpus") or {}
    util = event.get("util") or {}
    if gpus:
        parts = []
        for name in sorted(gpus):
            ids = ",".join(str(gpu) for gpu in gpus[name])
            usage = util.get(str(gpus[name][0])) if gpus[name] else None
            if usage is None:
                usage = util.get(name)
            parts.append(f"{name}: gpu{ids}" + (f" util={usage}%" if usage is not None else ""))
        lines.append("gpus: " + "; ".join(parts))
    util_keys = [key for key, value in util.items() if key not in gpus and value is not None]
    if util_keys:
        lines.append("gpu util: " + ", ".join(f"gpu{key}={util[key]}%" for key in sorted(util_keys)))
    evidence = event.get("evidence") or {}
    if evidence:
        lines.append("evidence:")
        for key in sorted(evidence):
            lines.append(f"  {key}: {_fmt_evidence(evidence[key])}")
    if event.get("unknown_gpus"):
        lines.append("note: GPU mapping unknown for " + ", ".join(event["unknown_gpus"])
                     + " - no stall detection for those containers")
    if (rule == "container_exited"
            and str(evidence.get("status") or "") != "removed"
            and evidence.get("exit_code") not in (0, "0", None)):
        lines.extend(_key_line_block(event.get("log_scan") or event.get("log_tail") or []))
    tail = [redact(str(line))[:LINE_MAX] for line in (event.get("log_tail") or [])][-TAIL_LINES:]
    if tail:
        lines.append(f"last {len(tail)} log lines:")
        lines.extend("  " + line for line in tail)
    if event.get("hint"):
        lines.append(f"hint: {event['hint']}")
    return "\n".join(lines)


def _human_bytes(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return ""


def _artefact_block(report: dict[str, Any] | None, *, final: bool,
                    success: bool) -> list[str]:
    """The digest's evidence that the job produced its declared output."""
    if not report:
        return []
    expected = int(report.get("expected") or 0)
    present = int(report.get("present") or 0)
    missing = [str(item) for item in (report.get("missing") or [])]
    head = (f"artefacts: {present}/{expected} present" if final
            else f"artefacts so far: {present}/{expected} present")
    if missing and final:
        head += "  MISSING " + ", ".join(missing)
    lines = [head]
    rows = list(report.get("patterns") or [])
    for row in rows[:MAX_ARTEFACT_ROWS]:
        pattern = str(row.get("pattern") or "?")
        count = int(row.get("count") or 0)
        if not count:
            lines.append(f"  {pattern}: MISSING (0 matches)")
            continue
        plural = "file" if count == 1 else "files"
        extra = "+" if row.get("truncated") else ""
        samples = []
        for sample in (row.get("samples") or [])[:artefacts_mod.MAX_SAMPLES]:
            label = str(sample.get("path") or "?")
            if sample.get("dir"):
                label += "/"
            elif sample.get("bytes") is not None:
                label += f" {_human_bytes(sample['bytes'])}"
            samples.append(label)
        detail = f"{count} {plural}{extra}"
        if samples:
            detail += " (" + ", ".join(samples) + ")"
        lines.append(f"  {pattern}: {detail}")
    hidden = len(rows) - MAX_ARTEFACT_ROWS
    if hidden > 0:
        lines.append(f"  ... {hidden} more pattern(s)")
    if final and missing and success:
        if present:
            lines.append(f"  note: exit 0 but {len(missing)} expected pattern(s) matched nothing;"
                         " the job may have skipped a step")
        else:
            lines.append("  note: exit 0 but none of the expected output exists;"
                         " the job may have skipped a step")
    return lines


def render_digest(digest: dict[str, Any]) -> str:
    job = digest.get("job", {})
    lines = [f"wakey job {job.get('id')}" + (f" ({job.get('name')})" if job.get("name") else "")]
    head = f"status: {digest.get('status')}"
    if digest.get("exit_code") is not None:
        head += f"  exit: {digest.get('exit_code')}"
    head += f"  duration: {digest.get('duration_s')}s"
    if digest.get("label"):
        head += f"  label: {digest.get('label')}"
    lines.append(head)
    status = str(digest.get("status") or "")
    final = status not in UNFINISHED_STATUSES
    block = _artefact_block(digest.get("artefacts"), final=final, success=status == "success")
    # A success wake leads with the evidence; a failure keeps its error first.
    if block and status == "success":
        lines.extend(block)
    if digest.get("hint") and not (block and status == "success"):
        lines.append(f"hint: {digest['hint']}")
    if digest.get("error_line"):
        lines.append(f"error: {digest['error_line']}")
    if job.get("command"):
        lines.append(f"cmd: {job['command']}")
    if block and status != "success":
        lines.extend(block)
    if digest.get("env"):
        lines.append("env: " + " ".join(f"{k}={v}" for k, v in digest["env"].items()))
    if digest.get("gpu"):
        lines.append("gpu: " + " | ".join(digest["gpu"]))
    tail = digest.get("tail") or []
    if tail:
        lines.append(f"tail (last {len(tail)} lines):")
        lines.extend("  " + line for line in tail)
    return "\n".join(lines)


def job_summary(directory: Path) -> str:
    meta = state.load_meta(directory)
    spec = state.load_spec(directory)
    started = float(meta.get("started_at") or 0.0)
    ended = meta.get("ended_at")
    duration = (float(ended) - started) if ended else (_time.time() - started) if started else 0.0
    argv = spec.get("argv") or []
    command = " ".join(str(part) for part in argv) if argv else str(meta.get("command") or "")
    name = spec.get("name") or meta.get("name") or ""
    label = meta.get("label") or ""
    status = meta.get("status") or "running"
    text = f"{directory.name}  {status:<8} {duration:6.1f}s"
    if label:
        text += f"  label={label}"
    if name:
        text += f"  ({redact(str(name))})"
    if command:
        text += "  " + redact(command)[:160]
    return text


def render_jobs(limit: int = 20) -> str:
    dirs = state.all_job_dirs()[:limit]
    if not dirs:
        return "no wakey jobs in " + str(state.jobs_dir())
    return "\n".join(job_summary(directory) for directory in dirs)
