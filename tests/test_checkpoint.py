"""Mid-job checkpoint: progress parsing, loss summary, and the fire rule."""
from __future__ import annotations

import math
from pathlib import Path

import pytest

from wakey import checkpoint

LINE = ("step 730 loss 2.16244 gold_in_band 98 masked 1 step_s 55.79 peak 22.8 GB t=41441s")
REGEX = (r"^step (?P<step>\d+) loss (?P<loss>[-\w.+eE]+) .*step_s (?P<step_s>[\d.]+) "
         r".*peak (?P<peak>[\d.]+) GB .*t=(?P<elapsed>\d+)s")


def test_progress_regex_needs_a_named_group():
    assert checkpoint.compile_progress("") is None
    with pytest.raises(checkpoint.CheckpointError):
        checkpoint.compile_progress(r"step (\d+)")
    with pytest.raises(checkpoint.CheckpointError):
        checkpoint.compile_progress(r"step (?P<step>\d+")  # unbalanced


def test_points_carry_step_loss_and_time():
    points = checkpoint.parse_points([LINE, "noise", ""], checkpoint.compile_progress(REGEX))
    assert len(points) == 1
    assert points[0]["step"] == 730 and points[0]["loss"] == pytest.approx(2.16244)
    assert points[0]["step_s"] == pytest.approx(55.79) and points[0]["peak"] == pytest.approx(22.8)


def test_summary_uses_the_step_total_for_percent_and_eta():
    lines = [LINE.replace("step 730", f"step {step}").replace("loss 2.16244", f"loss {loss}")
             for step, loss in ((10, 3.0), (20, 2.8), (30, 2.5))]
    points = checkpoint.parse_points(lines, checkpoint.compile_progress(REGEX))
    summary = checkpoint.summarise(points, total_steps=1500, expect_min=300,
                                   elapsed_s=3600)
    assert summary["percent"] == pytest.approx(2.0)
    assert summary["percent_source"] == "steps"
    assert summary["loss_first"] == pytest.approx(3.0)
    assert summary["loss"] == pytest.approx(2.5)
    assert summary["loss_min"] == pytest.approx(2.5)
    assert summary["loss_trend"] == "falling"
    assert summary["eta_s"] == pytest.approx((1500 - 30) * 55.79)


def test_summary_falls_back_to_the_clock_without_a_total():
    summary = checkpoint.summarise([], total_steps=None, expect_min=120, elapsed_s=3600)
    assert summary["percent"] == pytest.approx(50.0)
    assert summary["percent_source"] == "clock"
    assert summary["loss"] is None and summary["eta_s"] is None


def test_fire_rule_is_the_first_quarter_or_a_bad_loss():
    assert checkpoint.should_fire({"percent": 24.9}) == ""
    assert checkpoint.should_fire({"percent": 25.0}) == "pace"
    assert checkpoint.should_fire({"percent": 90.0}) == "pace"
    assert checkpoint.should_fire({"percent": 1.0}, bad_loss=True) == "nan"


def test_bad_loss_catches_nan_and_inf():
    assert checkpoint.is_bad_loss(float("nan")) is True
    assert checkpoint.is_bad_loss(float("inf")) is True
    assert checkpoint.is_bad_loss(2.0) is False
    assert checkpoint.is_bad_loss(None) is False


def test_trend_needs_two_points_and_bands_ten_percent():
    assert checkpoint.trend([]) == "unknown"
    assert checkpoint.trend([2.0]) == "unknown"
    assert checkpoint.trend([2.0, 1.5]) == "falling"
    assert checkpoint.trend([2.0, 2.05]) == "flat"
    assert checkpoint.trend([2.0, 3.0]) == "rising"


def test_read_tail_keeps_the_end_of_a_large_log(tmp_path: Path):
    path = tmp_path / "job.log"
    path.write_text("old line\n" + ("x" * 1000) + "\nstep 5 loss 1.0\n", encoding="utf-8")
    text = checkpoint.read_tail(str(path), 40)
    assert "step 5 loss 1.0" in text
    assert checkpoint.read_tail(str(tmp_path / "missing.log")) == ""


def test_nan_loss_point_is_kept_as_nan():
    lines = [LINE.replace("loss 2.16244", "loss nan")]
    points = checkpoint.parse_points(lines, checkpoint.compile_progress(REGEX))
    assert math.isnan(points[0]["loss"])
