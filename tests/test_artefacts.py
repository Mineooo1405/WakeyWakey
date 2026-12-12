"""Artefact expectations: bounded, read-only, relative to the job cwd."""
import os

from wakey import artefacts


def test_a_matching_file_is_present(tmp_path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.json").write_text("{}", encoding="utf-8")
    report = artefacts.check(["out/*.json"], str(tmp_path))
    assert report is not None
    assert report["expected"] == 1
    assert report["present"] == 1
    assert report["missing"] == []
    row = report["patterns"][0]
    assert row["count"] == 1 and row["truncated"] is False
    sample = row["samples"][0]
    assert sample["path"].endswith(os.path.join("out", "result.json"))
    assert sample["bytes"] == 2
    assert sample["dir"] is False


def test_a_missing_pattern_is_named(tmp_path) -> None:
    report = artefacts.check(["ckpt/epoch=9*"], str(tmp_path))
    assert report is not None
    assert report["present"] == 0
    assert report["missing"] == ["ckpt/epoch=9*"]
    assert report["patterns"][0]["samples"] == []


def test_a_directory_counts_as_present(tmp_path) -> None:
    (tmp_path / "outputs" / "run").mkdir(parents=True)
    report = artefacts.check(["outputs/run"], str(tmp_path))
    assert report["present"] == 1
    sample = report["patterns"][0]["samples"][0]
    assert sample["dir"] is True and sample["bytes"] is None


def test_recursive_glob(tmp_path) -> None:
    (tmp_path / "out" / "deep").mkdir(parents=True)
    (tmp_path / "out" / "deep" / "x.json").write_text("x", encoding="utf-8")
    report = artefacts.check(["out/**/*.json"], str(tmp_path))
    assert report["present"] == 1
    assert report["patterns"][0]["count"] == 1


def test_absolute_pattern(tmp_path) -> None:
    target = tmp_path / "abs.txt"
    target.write_text("hello", encoding="utf-8")
    report = artefacts.check([str(target)], str(tmp_path / "elsewhere"))
    assert report["present"] == 1
    assert report["patterns"][0]["samples"][0]["bytes"] == 5


def test_matches_are_capped_and_marked_truncated(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(artefacts, "MAX_MATCHES", 3)
    for index in range(5):
        (tmp_path / f"f{index}.json").write_text("x", encoding="utf-8")
    report = artefacts.check(["*.json"], str(tmp_path))
    row = report["patterns"][0]
    assert row["count"] == 3 and row["truncated"] is True
    assert len(row["samples"]) == artefacts.MAX_SAMPLES


def test_the_glob_budget_stops_a_slow_pattern(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(artefacts, "GLOB_BUDGET_S", -1.0)  # the deadline is already past
    for index in range(3):
        (tmp_path / f"f{index}.json").write_text("x", encoding="utf-8")
    report = artefacts.check(["*.json"], str(tmp_path))
    row = report["patterns"][0]
    assert row["count"] == 1 and row["truncated"] is True


def test_patterns_are_trimmed_and_deduplicated(tmp_path) -> None:
    (tmp_path / "a.json").write_text("x", encoding="utf-8")
    report = artefacts.check([None, " a.json ", "", "a.json"], str(tmp_path))
    assert report["expected"] == 1
    assert report["patterns"][0]["pattern"] == "a.json"
    assert report["present"] == 1


def test_no_expectations_means_no_report(tmp_path) -> None:
    assert artefacts.check([], str(tmp_path)) is None
    assert artefacts.check(None) is None
    assert artefacts.check(["", "  "]) is None


def test_a_pattern_with_a_secret_is_redacted(tmp_path) -> None:
    (tmp_path / "hf_abcdefghijklmnopqrstuvwxyz123456").write_text("x", encoding="utf-8")
    report = artefacts.check(["hf_*"], str(tmp_path))
    text = str(report)
    assert "abcdefghijklmnop" not in text
