"""``wakey docker run`` is the guarded server-side container launcher (L12)."""
from __future__ import annotations

from wakey import cli, docker


def test_docker_run_launches_through_guard(monkeypatch, capsys):
    seen: dict[str, object] = {}

    def fake_launch(image, command, *, name, mounts=None, timeout=60.0):
        seen.update(image=image, command=command, name=name, mounts=mounts)
        return "wakey-michael-l12"

    monkeypatch.setattr(docker, "launch", fake_launch)
    code = cli.main(["docker", "run", "--image", "alpine", "--name", "l12",
                     "--", "sh", "-c", "sleep 60; exit 5"])
    assert code == 0
    assert seen == {"image": "alpine", "command": ["sh", "-c", "sleep 60; exit 5"],
                    "name": "l12", "mounts": []}
    assert "wakey-michael-l12" in capsys.readouterr().out


def test_docker_rm_uses_guarded_remove(monkeypatch, capsys):
    seen: dict[str, str] = {}
    monkeypatch.setattr(docker, "remove", lambda name: seen.update(name=name) or True)
    code = cli.main(["docker", "rm", "--name", "l12"])
    assert code == 0
    assert seen == {"name": "l12"}
    assert "removed container l12" in capsys.readouterr().out


def test_docker_rm_failure_exit_code(monkeypatch):
    monkeypatch.setattr(docker, "remove", lambda name: False)
    assert cli.main(["docker", "rm", "--name", "x"]) == 1


def test_docker_run_passes_mounts(monkeypatch):

    seen: dict[str, object] = {}
    monkeypatch.setattr(docker, "launch",
                        lambda image, command, *, name, mounts=None, timeout=60.0:
                        seen.update(mounts=mounts) or "wakey-michael-x")
    cli.main(["docker", "run", "--image", "alpine", "--name", "x",
              "--mount", "/data/michael/wakeywakey/data:/data", "--", "true"])
    assert seen["mounts"] == [("/data/michael/wakeywakey/data", "/data")]
