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


def test_progress_summary_uses_the_jobs_elapsed_not_the_poll_time():
    points = checkpoint.parse_points([LINE.replace("step 730", "step 25")
                                      .replace("t=41441s", "t=25s")],
                                     checkpoint.compile_progress(REGEX))
    summary = checkpoint.summarise(points, total_steps=100, elapsed_s=37.5)
    assert summary["elapsed_s"] == pytest.approx(25.0)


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

HEADER = ("E_ARM_START e_both_s0 spec=qwen3-embedding-0.6b init=x steps=1500 "
          "lr=1e-5 tau=0.05 arm=both seed=0")


def test_header_total_reads_the_jobs_own_step_count():
    assert checkpoint.header_total([HEADER]) == 1500
    assert checkpoint.header_total(["optimiser AdamW; schedule steps 750 "
                                    "warmup 75 over 750 run steps"]) == 750
    assert checkpoint.header_total(["step 5 loss 2.0 step_s 1 peak 2 GB t=5s"]) is None


def test_the_configured_total_beats_the_header_schedule():
    """es750c prints its schedule (1500) but stops at 750; the family states 750."""
    lines = [HEADER] + [LINE.replace("step 730", "step 188")]
    points = checkpoint.parse_points(lines, checkpoint.compile_progress(REGEX))
    summary = checkpoint.summarise(points, total_steps=750, header_steps=1500)
    assert summary["total_steps"] == 750
    assert summary["percent"] == pytest.approx(100.0 * 188 / 750)
    assert summary["percent_source"] == "steps"


def test_a_header_stop_at_beats_everything():
    lines = ["steps=1500 stop_at=750", LINE.replace("step 730", "step 188")]
    assert checkpoint.header_stop_at(lines) == 750
    points = checkpoint.parse_points(lines, checkpoint.compile_progress(REGEX))
    summary = checkpoint.summarise(points, total_steps=1200, header_steps=1500,
                                   stop_at=checkpoint.header_stop_at(lines))
    assert summary["total_steps"] == 750


def test_without_a_configured_total_the_header_still_counts():
    lines = [HEADER] + [LINE.replace("step 730", "step 188")]
    points = checkpoint.parse_points(lines, checkpoint.compile_progress(REGEX))
    summary = checkpoint.summarise(points, total_steps=None, header_steps=750)
    assert summary["total_steps"] == 750


P179_HEADER = [
    "G292_START tag=es750_s0 steps=1500 stop_at=750 save_at=375,750 split=dev",
    "script_sha256 bf272eca2875bf00f1e822659930c91cd89214053652669198d97d23539b0b94 "
    "/data/DenseAnalysis/scripts/p179_quest_both_train.py",
    "optimiser AdamW lr 1e-05 wd 0.01 betas (0.9, 0.999) eps 1e-08 clip 1.0; "
    "schedule steps 1500 warmup 150 over 750 run steps; fp32; gradcache off",
]
P179_STEP = ("step 1 loss 3.79063 gold_in_band 99 masked 0 step_s 0.45 peak 3.2 GB t=13s")
P179_STEP_750 = ("step 750 loss 2.61601 gold_in_band 88 masked 1 step_s 0.14 "
                 "peak 3.5 GB t=119s")


def test_the_real_p179_header_names_the_stop_twice():
    """The wording as printed by p179 on 2026-12-14 (es750_s0.log, header lines)."""
    assert checkpoint.header_total(P179_HEADER) == 1500
    assert checkpoint.header_stop_at(P179_HEADER) == 750
    assert checkpoint.header_stop_at([P179_HEADER[2]]) == 750  # "over 750 run steps"


def test_the_real_p179_step_lines_parse():
    pattern = checkpoint.compile_progress(
        r"^step (?P<step>\d+) loss (?P<loss>[-\w.+eE]+) .*?step_s (?P<step_s>[\d.]+) "
        r".*?peak (?P<peak>[\d.]+) GB .*?t=(?P<elapsed>\d+)s")
    points = checkpoint.parse_points([P179_STEP, P179_STEP_750], pattern)
    assert [point["step"] for point in points] == [1.0, 750.0]
    assert points[-1]["loss"] == pytest.approx(2.61601)
    assert points[-1]["step_s"] == pytest.approx(0.14)
    assert points[-1]["peak"] == pytest.approx(3.5)
    summary = checkpoint.summarise(points, total_steps=750,
                                   header_steps=checkpoint.header_total(P179_HEADER),
                                   stop_at=checkpoint.header_stop_at(P179_HEADER),
                                   expect_min=750.0)
    assert summary["total_steps"] == 750
    assert summary["percent"] == pytest.approx(100.0)
    assert summary["eta_s"] == pytest.approx(0.0)


def test_standard_wakey_progress_line_needs_no_custom_regex():
    points = checkpoint.parse_points([
        "noise",
        "WAKEY step=25 total=100 loss=1.234",
        "WAKEY step=75 total=100 loss=nan",
    ], None)
    assert [point["step"] for point in points] == [25.0, 75.0]
    assert [point["total"] for point in points] == [100.0, 100.0]
    summary = checkpoint.summarise(points, expect_min=10.0)
    assert summary["percent"] == 75.0
    assert summary["percent_source"] == "steps"
    assert summary["total_steps"] == 100.0
    assert checkpoint.is_bad_loss(summary["loss"])
    assert checkpoint.should_fire(summary, bad_loss=True) == "nan"


def test_standard_wakey_progress_line_fires_progress_check_at_its_threshold():
    points = checkpoint.parse_points(["WAKEY step=25 total=100 loss=1.5"], None)
    summary = checkpoint.summarise(points)
    assert summary["percent"] == 25.0
    assert checkpoint.should_fire(summary, bad_loss=False, percent=25.0) == "pace"


TRAINER_LINE = "step 150 loss 2.85574 ... step_s 23.86"
WAKEY_LINE = "WAKEY step=150 total=1500 loss=2.93474287447"
AUX_PROGRESS_RE = checkpoint.compile_progress(
    r"^step (?P<step>\d+) loss (?P<loss>[-\w.+eE]+).*?step_s (?P<step_s>[\d.]+)"
    r"(?:.*?peak (?P<peak>[\d.]+) GB)?(?:.*?t=(?P<elapsed>\d+)s)?")


def test_wakey_step_total_and_loss_win_and_own_regex_only_fills_eta_fields():
    """The exact two-line report behind the lost p179 progress_check."""
    points = checkpoint.parse_points([TRAINER_LINE, WAKEY_LINE], AUX_PROGRESS_RE)
    assert len(points) == 1
    point = points[0]
    assert point["step"] == 150.0
    assert point["total"] == 1500.0
    assert point["loss"] == pytest.approx(2.93474287447)
    # The own-format loss was 2.85574; its timing is still useful for the ETA.
    assert point["step_s"] == pytest.approx(23.86)
    assert point["peak"] is None and point["elapsed"] is None

    summary = checkpoint.summarise(points, total_steps=999, expect_min=300,
                                   elapsed_s=9999)
    assert summary["step"] == 150.0
    assert summary["total_steps"] == 1500.0
    assert summary["percent"] == pytest.approx(10.0)
    assert summary["percent_source"] == "steps"
    assert summary["loss_first"] == pytest.approx(2.93474287447)
    assert summary["loss"] == pytest.approx(2.93474287447)
    assert summary["loss_min"] == pytest.approx(2.93474287447)
    assert summary["loss_trend"] == "unknown"
    assert summary["step_s"] == pytest.approx(23.86)
    assert summary["eta_s"] == pytest.approx((1500 - 150) * 23.86)


def test_loss_statistics_never_mix_own_mean_losses_with_wakey_points():
    reports = [
        (TRAINER_LINE, WAKEY_LINE),
        ("step 151 loss 2.50000 gold_in_band 98 masked 1 step_s 22.5 peak 23.1 GB t=3622s",
         "WAKEY step=151 total=1500 loss=3.1"),
        ("step 152 loss 2.10000 gold_in_band 98 masked 1 step_s 21.2 peak 23.4 GB t=3650s",
         "WAKEY step=152 total=1500 loss=3.4"),
    ]
    lines = [line for report in reports for line in report]
    points = checkpoint.parse_points(lines, AUX_PROGRESS_RE)
    assert [point["step"] for point in points] == [150.0, 151.0, 152.0]
    assert [point["loss"] for point in points] == pytest.approx(
        [2.93474287447, 3.1, 3.4])

    summary = checkpoint.summarise(points, total_steps=1, expect_min=300)
    # The own-format means fall (2.85574 -> 2.50 -> 2.10); the authoritative
    # WAKEY losses rise: not one of these fields may come from the other set.
    assert summary["loss_first"] == pytest.approx(2.93474287447)
    assert summary["loss"] == pytest.approx(3.4)
    assert summary["loss_min"] == pytest.approx(2.93474287447)
    assert summary["loss_trend"] == "rising"
    assert summary["step_s"] == pytest.approx(21.2)
    assert summary["eta_s"] == pytest.approx((1500 - 152) * 21.2)
    assert summary["peak"] == pytest.approx(23.4)
    assert summary["elapsed_s"] == pytest.approx(3650.0)


def test_bad_wakey_loss_is_never_replaced_by_the_finite_own_format_loss():
    points = checkpoint.parse_points(
        [TRAINER_LINE, "WAKEY step=150 total=1500 loss=nan"], AUX_PROGRESS_RE)
    assert math.isnan(points[0]["loss"])
    summary = checkpoint.summarise(points)
    assert math.isnan(summary["loss"])
    assert checkpoint.is_bad_loss(summary["loss"])
    assert summary["step_s"] == pytest.approx(23.86)


def test_without_wakey_lines_the_own_regex_still_owns_every_field():
    # No WAKEY line anywhere: the custom format remains authoritative just as
    # it was before the mixed-report fix.
    lines = [TRAINER_LINE,
             "step 151 loss 2.4 ... step_s 22.0 peak 23.0 GB t=3620s"]
    points = checkpoint.parse_points(lines, AUX_PROGRESS_RE)
    assert [point["step"] for point in points] == [150.0, 151.0]
    assert [point["loss"] for point in points] == pytest.approx([2.85574, 2.4])
    assert points[-1]["step_s"] == pytest.approx(22.0)
    assert points[-1]["peak"] == pytest.approx(23.0)
    assert points[-1]["elapsed"] == pytest.approx(3620.0)
    summary = checkpoint.summarise(points, total_steps=1500, expect_min=300)
    assert summary["loss_first"] == pytest.approx(2.85574)
    assert summary["loss"] == pytest.approx(2.4)
    assert summary["loss_min"] == pytest.approx(2.4)
    assert summary["loss_trend"] == "falling"
