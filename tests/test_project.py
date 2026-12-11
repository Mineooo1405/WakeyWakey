"""The project file schema: defaults, refusals, derived names and mounts."""
from __future__ import annotations

import json

import pytest

from wakey import project


DENSE = {
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
               "/data/michael/logicol:/data/logicol"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    },
    "images": {"allow": ["colbert-quest:v6"]},
}


def test_defaults_fill_the_whole_file():
    config = project.normalize({"project": "dense", "data_root": "/data/michael",
                                "images": {"allow": ["colbert-quest:v6"]}})
    assert config["version"] == project.VERSION
    assert config["owner"] == "michael"
    assert config["workdir"] == "/data/michael"
    assert config["mounts"] == {"ro": [{"host": "/data/michael", "target": "/data/michael",
                                                "mode": "ro"}], "rw": []}
    assert config["gpus"]["allowed"] == "all"
    assert config["gpus"]["min_free_mib"] == 20000
    assert config["gpus"]["free_polls"] == 2
    assert config["gpus"]["timeout_min"] == 720
    assert config["resources"] == {"cpus": "6", "memory": "48g", "shm": "16g"}
    assert config["images"]["pull"] == "never"
    assert config["min_free_gb"] == 50
    assert config["migration"]["mode"] == "shadow"
    assert config["legacy_patterns"] == []


def test_workdir_defaults_to_the_repo_directory_name():
    config = project.normalize({"project": "dense", "data_root": "/data/michael",
                                "repo": r"D:\workspace\DenseAnalysis",
                                "images": {"allow": ["x:1"]}})
    assert config["workdir"] == "/data/michael/DenseAnalysis"


@pytest.mark.parametrize("patch, message", [
    ({"project": "Dense Analysis"}, "project must match"),
    ({"images": {"allow": []}}, "images.allow must list at least one image"),
    ({"images": {"allow": ["x:1"], "pull": "always"}}, "images.pull must be one of never"),
    ({"resources": {"memory": "48g", "shm": "64g"}}, "shm must not exceed"),
    ({"resources": {"cpus": "0"}}, "resources.cpus"),
    ({"gpus": {"min_free_mib": 0, "free_polls": 0}}, "free_polls must be 1..10"),
    ({"data_root": "relative"}, "absolute server path"),
    ({"data_root": "/data/../etc"}, "must not contain"),
    ({"env": {"bad key": "1"}}, "invalid env key"),
    ({"env": {"A": "1"}, "env_whitelist": ["B"]}, "not in env_whitelist"),
    ({"legacy_patterns": ["^da_"]}, "needs a (?P<job>...) group"),
    ({"legacy_patterns": ["^da_(?P<job>[a-z"]}, "bad regex"),
    ({"migration": {"mode": "owner-please"}}, "migration.mode"),
])
def test_invalid_files_are_refused(patch, message):
    raw = {"project": "dense", "data_root": "/data/michael", "images": {"allow": ["x:1"]}}
    raw.update(patch)
    with pytest.raises(project.ProjectError) as caught:
        project.normalize(raw)
    assert message in str(caught.value)


def test_container_names_and_the_derived_pattern_round_trip():
    config = project.normalize(DENSE)
    assert project.name_prefix(config) == "wakey-michael-dense-"
    assert project.container_name(config, "p311") == "wakey-michael-dense-p311"
    regex = project.container_regex(config)
    assert regex == r"^wakey\-michael\-dense\-(?P<job>[A-Za-z0-9_.-]+)$"
    assert project.job_from_container(config, "wakey-michael-dense-p311") == "p311"
    assert project.job_from_container(config, "da_colbert_smoke") is None
    assert project.job_from_container(config, "wakey-michael-other-x") is None


def test_legacy_patterns_stay_watch_only():
    config = project.normalize({**DENSE,
                                "legacy_patterns": [r"^da_(?P<job>[A-Za-z0-9_.-]+)$"]})
    assert project.legacy_job(config, "da_colbert_smoke") == "colbert_smoke"
    assert project.legacy_job(config, "wakey-michael-dense-x") is None


def test_effective_gpus_and_max_concurrent():
    config = project.normalize(DENSE)
    assert project.effective_gpus(config, [3, 1, 2, 0]) == [0, 1, 2, 3]
    assert project.max_concurrent(config, [0, 1, 2, 3]) == 4
    explicit = project.normalize({**DENSE, "gpus": {"allowed": [2, 3], "max_concurrent": 1}})
    assert project.effective_gpus(explicit, [0, 1, 2, 3]) == [2, 3]
    assert project.max_concurrent(explicit, [0, 1, 2, 3]) == 1
    with pytest.raises(project.ProjectError) as caught:
        project.effective_gpus(explicit, [0, 1])
    assert "that the server does not have" in str(caught.value)


def test_explicit_mounts_let_the_container_path_differ_from_the_host():
    config = project.normalize(DENSE)
    assert project.host_path(config, "/data/DenseAnalysis/scripts/p311.py") == \
        "/data/michael/DenseAnalysis/scripts/p311.py"
    assert project.host_path(config, "/data/logicol/data/x.jsonl") == \
        "/data/michael/logicol/data/x.jsonl"
    assert project.host_path(config, "/data/DenseAnalysis/outputs/tmp/j1") == \
        "/data/michael/DenseAnalysis/outputs/tmp/j1"
    assert project.host_path(config, "/data/elsewhere/x") is None


def test_a_workdir_outside_data_root_needs_mounts():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({"project": "dense", "data_root": "/data/michael",
                           "workdir": "/data/DenseAnalysis", "images": {"allow": ["x:1"]}})
    assert "must be inside data_root" in str(caught.value)
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "workdir": "/data/not-mounted"})
    assert "not visible through any mount" in str(caught.value)


@pytest.mark.parametrize("mounts, message", [
    ({"ro": ["/data/michael:/"]}, "mounting / is never allowed"),
    ({"ro": ["/data/a:/x", "/data/b:/x"]}, "share the container path /x"),
    ({"rw": ["/data/x:relative"]}, "absolute server path"),
    ({"ro": "not-a-list"}, "must be a list"),
])
def test_mount_refusals(mounts, message):
    raw = {**DENSE, "mounts": mounts}
    with pytest.raises(project.ProjectError) as caught:
        project.normalize(raw)
    assert message in str(caught.value)


def test_a_single_path_mount_targets_itself():
    config = project.normalize({**DENSE, "mounts": {"ro": ["/data/michael/DenseAnalysis"]},
                                "workdir": "/data/michael/DenseAnalysis"})
    assert config["mounts"]["ro"][0] == {"host": "/data/michael/DenseAnalysis",
                                         "target": "/data/michael/DenseAnalysis", "mode": "ro"}
    assert project.host_path(config, "/data/michael/DenseAnalysis/x") == \
        "/data/michael/DenseAnalysis/x"


def test_mount_specs_refuse_anything_that_exposes_the_wakey_dir():
    wakey_dir = "/data/michael/wakeywakey"
    config = project.normalize(DENSE)
    specs = project.mount_specs(config, wakey_dir, "p311")
    assert [spec["mode"] for spec in specs] == ["ro", "ro", "rw"]
    exposed = project.normalize({**DENSE, "mounts": {"ro": ["/data/michael:/data"]}})
    with pytest.raises(project.ProjectError) as caught:
        project.mount_specs(exposed, wakey_dir, "p311")
    assert "would expose the wakey dir" in str(caught.value)
    inside = project.normalize({**DENSE, "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
        "rw": ["/data/michael/wakeywakey/state:/data/state"]}})
    with pytest.raises(project.ProjectError):
        project.mount_specs(inside, wakey_dir, "p311")


def test_mount_specs_substitute_the_job_and_keep_argv_order():
    config = project.normalize({**DENSE, "outputs": ["/data/DenseAnalysis/outputs/{job}"],
                                "mounts": {"ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
                                           "rw": ["/data/michael/DenseAnalysis/out/{job}:"
                                                  "/data/DenseAnalysis/out/{job}"]}})
    specs = project.mount_specs(config, "/data/michael/wakeywakey", "p311")
    assert specs[1] == {"host": "/data/michael/DenseAnalysis/out/p311",
                        "target": "/data/DenseAnalysis/out/p311", "mode": "rw"}


def test_docker_argv_is_exact():
    config = project.normalize({**DENSE, "env": {"HF_HOME": "/data/hf"},
                                "env_whitelist": ["HF_HOME"]})
    argv = project.docker_argv(config, ["python", "scripts/p311.py"], "p311", [2, 3],
                               "/data/michael/wakeywakey")
    assert argv == [
        "run", "-d", "--name", "wakey-michael-dense-p311",
        "--label", "wakey.owner=michael", "--label", "wakey.project=dense",
        "--label", "wakey.job=p311",
        "--gpus", '"device=2,3"',
        "--cpus", "6", "--memory", "48g", "--shm-size", "16g", "--pull=never",
        "-v", "/data/michael/DenseAnalysis:/data/DenseAnalysis:ro",
        "-v", "/data/michael/logicol:/data/logicol:ro",
        "-v", "/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs:rw",
        "-w", "/data/DenseAnalysis",
        "-e", "HF_HOME=/data/hf",
        "colbert-quest:v6", "python", "scripts/p311.py",
    ]
    cpu = project.docker_argv(config, ["python", "x.py"], "p311", [],
                              "/data/michael/wakeywakey")
    assert "--gpus" not in cpu


def test_save_load_and_the_cli_validate(tmp_path, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    text = json.loads(path.read_text(encoding="utf-8"))
    assert text["mounts"]["ro"][0]["target"] == "/data/DenseAnalysis"
    assert cli.main(["project", "validate", str(path)]) == 0
    captured = capsys.readouterr()
    assert "project: OK" in captured.out
    assert "mounts: /data/michael/DenseAnalysis:/data/DenseAnalysis:ro" in captured.out
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert cli.main(["project", "validate", str(broken)]) == 2
