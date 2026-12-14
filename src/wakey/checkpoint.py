"""Mid-job checkpoint: one wake at a quarter of the expected wall time.

The job log is the only progress signal a container has while it runs, so the
checkpoint parses it with the family's ``progress_regex`` (named groups
``step``, ``loss``, ``step_s``, ``peak``, ``elapsed``; all optional except
``step``).  When the family declares ``total_steps`` the percentage comes from
the step counter; without either the elapsed time against ``expect_min`` is
used, and the event says which source it used.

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

# "… steps=1500", "schedule steps 1500", "steps: 750". The job log prints the
# real total in its header; a family's ``total_steps`` is only a fallback.
HEADER_TOTAL_RE = re.compile(r"(?<![\w.])steps\s*[=:]?\s*(\d+)", re.IGNORECASE)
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


def parse_points(lines: Iterable[str], pattern: "re.Pattern[str] | None") -> list[dict[str, Any]]:
    """Every matching log line becomes a point; the last MAX_POINTS are kept."""
    if pattern is None:
        return []
    points: list[dict[str, Any]] = []
    for line in lines:
        found = pattern.search(line)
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
              header_steps: float | None = None, expect_min: float = 0.0,
              elapsed_s: float = 0.0) -> dict[str, Any]:
    """The checkpoint payload: percentage, loss summary, step time and ETA.

    ``header_steps`` (the total the job itself printed) wins over the family's
    configured ``total_steps``: a job that runs fewer steps than its family
    expects must still get its checkpoint at the real quarter point.
    """
    total = header_steps if header_steps else total_steps
    for point in reversed(points):
        if point.get("total"):
            total = float(point["total"])
            break
    last = points[-1] if points else {}
    step = float(last.get("step") or 0.0)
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
