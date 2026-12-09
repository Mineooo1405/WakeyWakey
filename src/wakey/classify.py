"""Regex classifier for the failure modes we actually hit."""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_ERROR_LINE = 300

# A Python traceback's final line, e.g. "NameError: name 'x' is not defined",
# "FileNotFoundError: dataset_info.json", "SystemExit: 3".
EXCEPTION_LINE = re.compile(
    r"^(?P<cls>[A-Za-z_][A-Za-z0-9_.]*"
    r"(?:Error|Exception|Exit|Interrupt|Warning|Fault|Failure))(?::\s?(?P<msg>.*))?$"
)
TRACEBACK_MARKER = "Traceback (most recent call last)"


@dataclass(frozen=True)
class Rule:
    label: str
    patterns: tuple[re.Pattern[str], ...]


RULES: tuple[Rule, ...] = (
    Rule(
        "oom",
        (
            re.compile(r"torch\.cuda\.OutOfMemoryError"),
            re.compile(r"CUDA out of memory"),
            re.compile(r"OutOfMemoryError"),
            re.compile(r"CUDA error: out of memory"),
            re.compile(r"cudaErrorMemoryAllocation"),
        ),
    ),
    Rule(
        "killed",
        (
            re.compile(r"^Killed\b"),
            re.compile(r"SIGKILL|SIGTERM|SIGSEGV"),
            re.compile(r"\bSegmentation fault\b"),
            re.compile(r"\bTerminated\b"),
            re.compile(r"exit code (137|143|130)\b"),
        ),
    ),
    Rule(
        "hf_offline_cache_miss",
        (
            re.compile(r"OfflineModeIsEnabled"),
            re.compile(r"LocalEntryNotFoundError"),
            re.compile(r"offline mode is enabled", re.I),
            re.compile(r"local_files_only", re.I),
            re.compile(r"couldn't connect to '?https://huggingface\.co"),
        ),
    ),
    Rule(
        "glob_match",
        (
            re.compile(r"\b0\s+\w+\s+(caches?|files?|documents?|items?|matches)\b.{0,60}\bmatch", re.I),
            re.compile(r"expected exactly one", re.I),
            re.compile(r"glob\b.{0,40}(no match|0 match|matched 0)", re.I),
            re.compile(r"\bno files matched\b", re.I),
        ),
    ),
    Rule(
        "missing_file",
        (
            re.compile(r"FileNotFoundError"),
            re.compile(r"No such file or directory"),
            re.compile(r"\bFileNotFound\b"),
            re.compile(r"Errno 2\b"),
        ),
    ),
    Rule(
        "docker_gpus_arg",
        (
            re.compile(r"--gpus[\s=]"),
            re.compile(r"could not select device driver", re.I),
            re.compile(r"invalid reference format", re.I),
            re.compile(r"device=0,1,2,3"),
        ),
    ),
    Rule(
        "import_error",
        (
            re.compile(r"ModuleNotFoundError"),
            re.compile(r"^\s*ImportError\b"),
            re.compile(r"No module named"),
        ),
    ),
    Rule(
        "guard_reject",
        (
            re.compile(r"refusing to run", re.I),
            re.compile(r"refuse to (run|start|launch)", re.I),
            re.compile(r"already running", re.I),
            re.compile(r"duplicate (run|launch|job)", re.I),
            re.compile(r"\bguard\b.{0,40}(reject|refus|skip)", re.I),
        ),
    ),
)

HINTS: dict[str, str] = {
    "success": "exited cleanly; check the artefacts you expected exist",
    "stall": "log stopped growing: process may be blocked on IO or a lock; check ps/GPU state",
    "timeout": "hitting the wall-clock budget: raise --timeout or shrink the job",
    "oom": "GPU/host OOM: reduce batch size or sequence length, free memory, retry",
    "killed": "process was killed (OOM killer or operator): check dmesg and free memory",
    "hf_offline_cache_miss": "offline HF lookup failed: HF_HOME must point at the hub root (/hf, not /hf/hub); ensure refs/main exists or run with HF_HUB_OFFLINE=0",
    "glob_match": "the glob matched nothing or several files: print the real paths before expecting exactly one",
    "missing_file": "a required input is missing: check the path/copy step before rerunning",
    "docker_gpus_arg": "docker --gpus takes a CSV list without duplicates: use --gpus '\"device=0,1,2,3\"' or --gpus all",
    "import_error": "a module is missing: check the venv/uv sync for this job's interpreter",
    "guard_reject": "a guard refused the run (duplicate/already running): inspect the existing run before retrying",
    "exception": "an uncaught Python exception: fix the final 'XxxError: message' line; the frame above it gives file:line",
    "unknown_failure": "no known pattern matched: read the tail and add a rule if this repeats",
}


def _clip(line: str) -> str:
    line = " ".join(line.strip().split())
    return line[:MAX_ERROR_LINE]


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return _clip(line)
    return ""


def _match_line(text: str, rule: Rule) -> str | None:
    for line in text.splitlines():
        if not line.strip():
            continue
        for pattern in rule.patterns:
            if pattern.search(line):
                return _clip(line)
    for pattern in rule.patterns:
        found = pattern.search(text)
        if found:
            return _clip(found.group(0))
    return None


def final_exception_line(text: str) -> str:
    """The last 'XxxError: message' line of a Python traceback, if any."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if EXCEPTION_LINE.match(stripped):
            return _clip(stripped)
    return ""


def classify(text: str, exit_code: int | None, event_type: str = "finished") -> tuple[str, str, str]:
    """Return (label, key error line, hint)."""
    if event_type == "stall":
        return "stall", _last_line(text), HINTS["stall"]
    if event_type == "timeout":
        return "timeout", _last_line(text), HINTS["timeout"]
    if exit_code == 0:
        return "success", "", HINTS["success"]
    exception_line = final_exception_line(text)
    for rule in RULES:
        line = _match_line(text, rule)
        if line:
            return rule.label, exception_line or line, HINTS[rule.label]
    if TRACEBACK_MARKER in text:
        return "exception", exception_line or _last_line(text), HINTS["exception"]
    if exit_code in (-9, -15, 137, 143, 130):
        return "killed", _last_line(text), HINTS["killed"]
    return "unknown_failure", _last_line(text), HINTS["unknown_failure"]
