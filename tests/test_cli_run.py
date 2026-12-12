"""CLI: --expect reaches the supervisor without spawning anything."""
import pytest

from wakey import cli


def _fake_start(tmp_path, seen):
    def start(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return {"job_id": "j-test", "dir": str(tmp_path), "log": str(tmp_path / "job.log")}
    return start


def test_run_forwards_every_expect_glob(tmp_path, monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(cli.supervisor, "start_job", _fake_start(tmp_path, seen))
    code = cli.main(["run", "--name", "train", "--expect", "out/*.json",
                     "--expect", "ckpt/epoch=9*", "--", "python", "train.py"])
    assert code == 0
    assert seen["argv"] == ["python", "train.py"]
    assert seen["name"] == "train"
    assert seen["expect"] == ["out/*.json", "ckpt/epoch=9*"]


def test_a_plain_run_has_no_expectations(tmp_path, monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(cli.supervisor, "start_job", _fake_start(tmp_path, seen))
    assert cli.main(["run", "--", "true"]) == 0
    assert seen["expect"] == []


def test_watch_refuses_expect_for_a_container(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["watch", "--container", "wakey-michael-x", "--expect", "out/*.json"])
    assert excinfo.value.code == 2
    assert "--expect cannot check paths inside a container" in capsys.readouterr().err
