"""Mid-job checkpoint: one wake at a quarter of the expected wall time.

The job log is the only progress signal a container has while it runs, so the
checkpoint parses it with the family's ``progress_regex`` (named groups
``step``, ``loss``, ``step_s``, ``peak``, ``elapsed``; all optional except
``step``).  A trainer that also prints standard ``WAKEY step=... total=...
loss=...`` lines gets those lines for ``step``, ``total`` and every loss
statistic; its own regex then only supplies auxiliary measurements WAKEY
lacks, such as ``step_s``, ``peak`` and ``elapsed``.  When the family declares
``total_steps`` the percentage comes from the step counter; without either
the elapsed time against ``expect_min`` is used, and the event says which
source it used.

A loss that is nan or inf wakes immediately: that is the one progress signal
that never needs a wait.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Iterable

TAIL_BYTES = 262_144
MAX_POINTS = 4000
TREND_POINTS = 10
FIRST_WAKE_PERCENT = 25.0
MIN_EXPECT_MIN = 30.0
PROGRESS_GROUPS = ("step", "loss", "step_s", "peak", "elapsed", "total")
# These three can describe the same report in two formats with different
# meanings (for example the trainer's 10-step mean loss and the exact WAKEY
# loss).  When standard lines are present they own all three outright.
WAKEY_AUTHORITATIVE_GROUPS = ("step", "total", "loss")
# Extra measurements only the project's own format may carry.  They enrich a
# matching WAKEY report but are never substituted for its step/total/loss.
WAKEY_FILL_GROUPS = ("step_s", "peak", "elapsed")
STANDARD_PROGRESS_RE = re.compile(
    r"\bWAKEY\s+step=(?P<step>\d+)\s+total=(?P<total>\d+)\s+loss=(?P<loss>[^\s]+)")

# "… steps=1500", "schedule steps 1500", "steps: 750". A header may print the
# *schedule* length while the job stops early (es750c: schedule 1500, stop-at
# 750), so a header ``stop_at`` wins, then the family's configured
# ``total_steps``, then the header's ``steps``.
HEADER_TOTAL_RE = re.compile(r"(?<![\w.])steps\s*[=:]?\s*(\d+)", re.IGNORECASE)
HEADER_STOP_RE = re.compile(r"(?<![\w.])stop[_-]?at\s*[=:]?\s*(\d+)", re.IGNORECASE)
# p179 prints both: "G292_START … steps=1500 stop_at=750" and, one line later,
# "schedule steps 1500 warmup 150 over 750 run steps".  Either names the stop.
HEADER_OVER_RE = re.compile(r"(?<![\w.])over\s+(\d+)\s+run\s+steps?\b", re.IGNORECASE)
HEADER_LINES = 60


class CheckpointError(ValueError):
    """A progress regex or a config value cannot be used."""


def compile_progress(regex: str) -> "re.Pattern[str] | None":
    """Compile the family's progress regex, refusing one without usable groups."""
    text = str(regex or "").strip()
    if not text:
        return None
    try:
        pattern = re.compile(text)
    except re.error as exc:
        raise CheckpointError(f"progress_regex is not a regex: {exc}") from exc
    if not any(name in pattern.groupindex for name in PROGRESS_GROUPS):
        raise CheckpointError("progress_regex needs at least one named group of "
                              + ", ".join(PROGRESS_GROUPS))
    return pattern


def header_total(lines: Iterable[str]) -> int | None:
    """The total step count printed in a job log header, if any."""
    for index, line in enumerate(lines):
        if index >= HEADER_LINES:
            break
        found = HEADER_TOTAL_RE.search(line or "")
        if not found:
            continue
        try:
            value = int(found.group(1))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def header_stop_at(lines: Iterable[str]) -> int | None:
    """The step the job stops at: ``stop_at=750`` or ``over 750 run steps``."""
    head = list(lines)[:HEADER_LINES]
    for pattern in (HEADER_STOP_RE, HEADER_OVER_RE):
        for line in head:
            found = pattern.search(line or "")
            if not found:
                continue
            try:
                value = int(found.group(1))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return None


def _number(value: str | None) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _matching_points(lines: Iterable[str], pattern: "re.Pattern[str]") -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for line in lines:
        found = pattern.search(line or "")
        if not found:
            continue
        groups = found.groupdict()
        step = _number(groups.get("step"))
        if step is None:
            continue
        point = {
            "step": step,
            "loss": _number(groups.get("loss")),
            "step_s": _number(groups.get("step_s")),
            "peak": _number(groups.get("peak")),
            "elapsed": _number(groups.get("elapsed")),
            "total": _number(groups.get("total")),
        }
        points.append(point)
        if len(points) > MAX_POINTS:
            points = points[-MAX_POINTS:]
    return points


def parse_points(lines: Iterable[str], pattern: "re.Pattern[str] | None") -> list[dict[str, Any]]:
    """Return progress points, preferring standard WAKEY lines when any exist.

    A trainer may print its own report and then a WAKEY line for the same step.
    Their loss values are not interchangeable: the trainer may average several
    steps while WAKEY reports one exact value.  Once a WAKEY point is present,
    its ``step``, ``total`` and ``loss`` are authoritative for every loss
    statistic (first, current, minimum and trend).  The project's regex may
    enrich a point with measurements WAKEY lacks (step time, peak memory,
    elapsed time), matched by step.  Custom-only points are not retained in
    that mode, so the two formats can never be mixed.

    If there are no WAKEY lines, a configured project regex behaves exactly as
    before.  With neither a project regex nor WAKEY lines there are no points.
    """
    rows = list(lines)
    wakey_points = _matching_points(rows, STANDARD_PROGRESS_RE)
    if not wakey_points:
        return _matching_points(rows, pattern) if pattern is not None else []

    if pattern is not None:
        # Several reports can share a step, and a permissive custom pattern can
        # match both lines.  Keep the latest non-empty auxiliary measurement
        # for each step rather than letting a WAKEY line clear it with None.
        measurements: dict[float, dict[str, float]] = {}
        for point in _matching_points(rows, pattern):
            bucket = measurements.setdefault(point["step"], {})
            for name in WAKEY_FILL_GROUPS:
                value = point.get(name)
                if value is not None:
                    bucket[name] = value
        for point in wakey_points:
            fill = measurements.get(point["step"], {})
            for name in WAKEY_FILL_GROUPS:
                if point.get(name) is None and name in fill:
                    point[name] = fill[name]
    return wakey_points


def read_tail(path: str, limit: int = TAIL_BYTES) -> str:
    """The last ``limit`` bytes of a log file, read-only, plus a partial first line."""
    target = Path(path)
    try:
        with target.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace")
    if size > limit and "\n" in text:
        text = text.split("\n", 1)[1]
    return text


def is_bad_loss(value: float | None) -> bool:
    return value is not None and (math.isnan(value) or math.isinf(value))


def summarise(points: list[dict[str, Any]], *, total_steps: float | None = None,
              header_steps: float | None = None, stop_at: float | None = None,
              expect_min: float = 0.0,
              elapsed_s: float = 0.0) -> dict[str, Any]:
    """The checkpoint payload: percentage, loss summary, step time and ETA.

    Precedence: a checkpoint line's own ``total`` group, then the header's
    ``stop_at``, then the family's configured ``total_steps``, then the header's
    ``steps``.  A header prints the *schedule* length, which can exceed the steps
    the job actually runs (es750c: schedule 1500, stops at 750); the operator's
    configured number is the better statement of what the job will do.
    """
    total = stop_at if stop_at else (total_steps if total_steps else header_steps)
    for point in reversed(points):
        if point.get("total"):
            total = float(point["total"])
            break
    last = points[-1] if points else {}
    step = float(last.get("step") or 0.0)
    # A progress line's elapsed= is measured by the job itself.  Prefer it to
    # the wall time at which the daemon's poll happened to see the line.
    if last.get("elapsed") is not None:
        elapsed_s = float(last["elapsed"])
    percent = None
    source = "none"
    if total and total > 0 and step > 0:
        percent = min(100.0, 100.0 * step / total)
        source = "steps"
    elif expect_min > 0 and elapsed_s > 0:
        percent = min(100.0, 100.0 * elapsed_s / (expect_min * 60.0))
        source = "clock"
    window = [point["loss"] for point in points[-TREND_POINTS:]
              if point.get("loss") is not None]
    first_loss = next((point["loss"] for point in points if point.get("loss") is not None), None)
    step_s = float(last.get("step_s") or 0.0) or None
    eta_s = None
    if step_s and total and step:
        eta_s = max(0.0, (total - step) * step_s)
    return {
        "percent": percent,
        "percent_source": source,
        "step": step or None,
        "total_steps": total,
        "loss_first": first_loss,
        "loss": last.get("loss"),
        "loss_min": min(window) if window else None,
        "loss_trend": trend(window),
        "points": len(points),
        "step_s": step_s,
        "eta_s": eta_s,
        "elapsed_s": elapsed_s or None,
        "peak": last.get("peak"),
        "expect_min": expect_min or None,
    }


def trend(losses: list[float]) -> str:
    """``falling``/``flat``/``rising`` over the last few points (10 % band)."""
    if len(losses) < 2:
        return "unknown"
    first, last = losses[0], losses[-1]
    if abs(first) < 1e-12:
        return "flat"
    delta = (last - first) / abs(first)
    if delta < -0.1:
        return "falling"
    if delta > 0.1:
        return "rising"
    return "flat"


def should_fire(summary: dict[str, Any], *, bad_loss: bool = False,
                percent: float = FIRST_WAKE_PERCENT) -> str:
    """``nan`` for a bad loss, ``pace`` at the first wake threshold, else ''."""
    if bad_loss:
        return "nan"
    got = summary.get("percent")
    if got is not None and float(got) >= percent:
        return "pace"
    return ""
