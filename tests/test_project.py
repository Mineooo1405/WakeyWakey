"""The project file schema: defaults, refusals, container names, mounts, plans."""
from __future__ import annotations

import json
import copy
from pathlib import Path

import pytest

from wakey import project, rules


DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "dense_",
                  "legacy_patterns": [r"^da_(?P<job>[A-Za-z0-9_.-]+)$"]},
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
               "/data/michael/logicol:/data/logicol",
               "/data/michael/.hf_cache:/hf"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
        "rw_by_family": {"hf_cache": ["/data/michael/.hf_cache:/hf"]},
    },
    "gpus": {"allowed": [0, 1, 2, 3], "min_free_mib": 23000, "free_polls": 2,
             "max_concurrent": 4},
    "families": {"default": {"timeout_min": 60, "output_gb": 5},
                 "train_e5_base": {"timeout_min": 960, "output_gb": 40},
                 "hf_cache": {"timeout_min": 120, "output_gb": 10}},
    "images": {"allow": ["9fc6ed1139f3"]},
}


def test_defaults_fill_the_whole_file():
    config = project.normalize({"project": "dense", "data_root": "/data/michael",
                                "container": {"prefix": "dense_"},
                                "mounts": {"ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"]},
                                "workdir": "/data/DenseAnalysis",
                                "images": {"allow": ["9fc6ed1139f3"]}})
    assert config["version"] == project.VERSION == 2
    assert config["owner"] == "michael"
    assert config["gpus"] == {"allowed": [], "min_free_mib": 20000, "free_polls": 2,
                              "max_concurrent": 0}
    assert config["resources"] == {}
    assert config["images"]["pull"] == "never"
    assert config["disk"] == {"min_free_gb": 50.0, "headroom": 1.5}
    assert config["families"] == {"default": {"timeout_min": 60, "output_gb": 5.0,
                                              "max_concurrent": 1,
                                              "progress_check_at": 0.25,
                                              "checkpoint_at": 0.25}}
    assert config["default_family"] == "default"
    assert config["family_match"] == []
    assert config["plans"] == {}
    assert config["migration"]["mode"] == "shadow"
    assert config["migration"]["cron_contains"] == ""
    assert config["external_watcher"] == config["migration"]
    assert config["migration"]["watchers"] == []
    assert config["container"]["legacy_patterns"] == []


def test_workdir_defaults_to_the_repo_directory_name():
    config = project.normalize({**DENSE, "repo": r"D:\workspace\DenseAnalysis",
                                "workdir": "",
                                "mounts": {"ro": ["/data/michael/DenseAnalysis:"
                                                  "/data/michael/DenseAnalysis"]}})
    assert config["workdir"] == "/data/michael/DenseAnalysis"


def test_invisible_default_workdir_is_refused_not_silently_mounted():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "repo": "Elsewhere", "workdir": ""})
    assert "is not visible through any mount" in str(caught.value)


def test_version_one_is_refused_with_the_migration_path():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "version": 1})
    assert "regenerate the file with `wakey project init --container-prefix" in str(caught.value)


@pytest.mark.parametrize("patch, message", [
    ({"project": "Dense Analysis"}, "project must match"),
    ({"container": {"prefix": ""}}, "container.prefix is required"),
    ({"container": {"prefix": "dense"}}, "ends with _ or -"),
    ({"container": {"prefix": "Dense_"}}, "ends with _ or -"),
    ({"images": {"allow": []}}, "images.allow must list at least one image"),
    ({"images": {"allow": ["colbert-quest:v6"]}}, "is not an image ID"),
    ({"images": {"allow": ["9fc6ed1139f3"], "pull": "always"}}, "images.pull must be one of never"),
    ({"families": {"default": {"timeout_min": 0, "output_gb": 1}}}, "timeout_min must be 1..10080"),
    ({"families": {"default": {"timeout_min": 10, "output_gb": -1}}}, "output_gb"),
    ({"families": {}, "default_family": "default"}, "families must be a non-empty object"),
    ({"default_family": "ghost"}, "names no family"),
    ({"families": {"default": {"timeout_min": 10, "output_gb": 1, "image": "2a3b4c5d6e7f"}}},
     "is not in images.allow"),
    ({"resources": {"memory": "48g", "shm": "64g"}}, "shm must not exceed"),
    ({"resources": {"cpus": "0"}}, "resources.cpus"),
    ({"gpus": {"min_free_mib": 0, "free_polls": 0}}, "free_polls must be 1..10"),
    ({"data_root": "relative"}, "absolute server path"),
    ({"data_root": "/data/../etc"}, "must not contain"),
    ({"env": {"bad key": "1"}}, "invalid env key"),
    ({"env": {"A": "1"}, "env_whitelist": ["B"]}, "not in env_whitelist"),
    ({"container": {"prefix": "dense_", "legacy_patterns": ["^da_"]}},
     "needs a (?P<job>...) group"),
    ({"container": {"prefix": "dense_", "legacy_patterns": ["^da_(?P<job>[a-z"]}}, "bad regex"),
    ({"migration": {"mode": "owner-please"}}, "migration.mode"),
    ({"plans": {"default": {"config_sha256": "short"}}}, "sha256 hex digest"),
    ({"plans": {"ghost": {"config_sha256": "a" * 64}}}, "names no family"),
])
def test_invalid_files_are_refused(patch, message):
    raw = dict(DENSE)
    raw.update(patch)
    with pytest.raises(project.ProjectError) as caught:
        project.normalize(raw)
    assert message in str(caught.value)


# ---------------------------------------------------------------------------
# container names: a per-project prefix, never derived
# ---------------------------------------------------------------------------

def test_container_names_come_from_the_configured_prefix():
    config = project.normalize(DENSE)
    assert project.name_prefix(config) == "dense_"
    assert project.container_name(config, "p311") == "dense_p311"
    assert project.container_regex(config) == r"^dense_(?P<job>[A-Za-z0-9_.-]+)$"
    assert project.job_from_container(config, "dense_p311") == "p311"
    assert project.job_from_container(config, "da_colbert_smoke") is None
    assert project.job_from_container(config, "wakey-michael-dense-p311") is None


def test_match_patterns_are_the_prefix_then_legacy_names():
    config = project.normalize(DENSE)
    patterns = project.match_patterns(config)
    assert patterns[0] == r"^dense_(?P<job>[A-Za-z0-9_.-]+)$"
    assert patterns[1] == r"^da_(?P<job>[A-Za-z0-9_.-]+)$"


def test_legacy_patterns_stay_watch_only():
    config = project.normalize(DENSE)
    assert project.legacy_job(config, "da_colbert_smoke") == "colbert_smoke"
    assert project.legacy_job(config, "dense_colbert_smoke") is None


def test_setting_a_prefix_moves_the_old_one_to_legacy():
    config = project.normalize(DENSE)
    updated = project.set_container_prefix(config, "dense_analysis_")
    assert updated["container"]["prefix"] == "dense_analysis_"
    assert r"^dense_(?P<job>[A-Za-z0-9_.-]+)$" in updated["container"]["legacy_patterns"]
    assert project.container_name(updated, "p311") == "dense_analysis_p311"
    assert project.legacy_job(updated, "dense_p311") == "p311"
    with pytest.raises(project.ProjectError):
        project.set_container_prefix(updated, "Bad Prefix")


def test_a_job_name_that_breaks_the_docker_name_is_refused():
    config = project.normalize({**DENSE, "container": {"prefix": "d" * 30 + "_"}})
    with pytest.raises(project.ProjectError) as caught:
        project.container_name(config, "x" * 40)
    assert "valid docker name" in str(caught.value)


# ---------------------------------------------------------------------------
# GPUs, families, disk
# ---------------------------------------------------------------------------

def test_effective_gpus_are_declared_and_must_exist():
    config = project.normalize(DENSE)
    assert project.effective_gpus(config, [3, 1, 2, 0]) == [0, 1, 2, 3]
    assert project.max_concurrent(config, [0, 1, 2, 3]) == 4
    explicit = project.normalize({**DENSE, "gpus": {"allowed": [2, 3]}})
    assert project.effective_gpus(explicit, [0, 1, 2, 3]) == [2, 3]
    assert project.max_concurrent(explicit, [0, 1, 2, 3]) == 2
    with pytest.raises(project.ProjectError) as caught:
        project.effective_gpus(explicit, [0, 1])
    assert "that the server does not have" in str(caught.value)
    none = project.normalize({**DENSE, "gpus": {"allowed": []}})
    assert project.effective_gpus(none, [0, 1]) == []
    assert project.max_concurrent(none, [0, 1]) == 1
    assert any(line.startswith("gpus: none") for line in project.summary(none))


def test_families_carry_their_own_timeout_and_output_estimate():
    config = project.normalize(DENSE)
    assert project.timeout_for(config, "train_e5_base") == 960
    assert project.timeout_for(config) == 60
    assert project.disk_threshold_gb(config) == 50 + 1.5 * 5
    assert project.disk_threshold_gb(config, "train_e5_base") == 50 + 1.5 * 40
    with pytest.raises(project.ProjectError) as caught:
        project.timeout_for(config, "ghost")
    assert "unknown job family" in str(caught.value)


def test_a_family_may_pin_its_own_image():
    config = project.normalize({**DENSE,
                                "images": {"allow": ["9fc6ed1139f3", "f4fd45efe541"]},
                                "families": {"default": {"timeout_min": 10, "output_gb": 1},
                                             "qwen": {"timeout_min": 10, "output_gb": 1,
                                                      "image": "f4fd45efe541"}}})
    assert project.image_for(config, "qwen") == "f4fd45efe541"
    assert project.image_for(config) == "9fc6ed1139f3"


def test_a_family_carries_its_own_checkpoint_fraction_and_expected_wall_time():
    config = project.normalize({**DENSE, "families": {
        "qf": {"timeout_min": 120, "output_gb": 10},
        "both": {"timeout_min": 3300, "output_gb": 40, "checkpoint_at": 0.10,
                 "expect_min": 1633},
    }, "default_family": "qf"})
    assert config["families"]["qf"]["checkpoint_at"] == 0.25   # legacy alias of the default fraction
    assert config["families"]["qf"]["progress_check_at"] == 0.25
    assert config["families"]["both"]["checkpoint_at"] == 0.10
    assert config["families"]["both"]["expect_min"] == 1633.0
    # 0 is a real value: "this family has no checkpoint" (no progress lines), so a
    # pure encode/rank pass is not woken twice for the same job.
    off = project.normalize({**DENSE, "families": {
        "qf": {"timeout_min": 120, "output_gb": 10, "checkpoint_at": 0}}})
    assert off["families"]["qf"]["checkpoint_at"] == 0.0
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "families": {
            "qf": {"timeout_min": 120, "output_gb": 10, "checkpoint_at": 1.5}}})
    assert "progress_check_at must be" in str(caught.value)


def test_family_match_names_the_family_of_a_watcher_launched_job():
    config = project.normalize({**DENSE,
                                "families": {"qf": {"timeout_min": 120, "output_gb": 10},
                                             "both": {"timeout_min": 3300, "output_gb": 40},
                                             "smoke": {"timeout_min": 20, "output_gb": 2}},
                                "default_family": "qf",
                                "family_match": [{"pattern": "^e_both_", "family": "both"}]})
    assert project.family_for_name(config, "e_both_s0") == ("both", True)
    assert project.family_for_name(config, "e5b_qfT_s2") == ("qf", False)
    assert project.family_for_name(config, "da_e_both_s0") == ("qf", False)
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "families": {"qf": {"timeout_min": 10, "output_gb": 1}},
                           "default_family": "qf",
                           "family_match": [{"pattern": "^e_both_", "family": "ghost"}]})
    assert "names no family" in str(caught.value)
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "families": {"qf": {"timeout_min": 10, "output_gb": 1}},
                           "default_family": "qf",
                           "family_match": [{"pattern": "^(e_both_", "family": "qf"}]})
    assert "family_match[0].pattern" in str(caught.value)


# ---------------------------------------------------------------------------
# mounts
# ---------------------------------------------------------------------------

def test_explicit_mounts_let_the_container_path_differ_from_the_host():
    config = project.normalize(DENSE)
    assert project.host_path(config, "/data/DenseAnalysis/scripts/p311.py") == \
        "/data/michael/DenseAnalysis/scripts/p311.py"
    assert project.host_path(config, "/data/logicol/data/x.jsonl") == \
        "/data/michael/logicol/data/x.jsonl"
    assert project.host_path(config, "/hf/hub/models") == "/data/michael/.hf_cache/hub/models"
    assert project.host_path(config, "/data/elsewhere/x") is None


def test_mounting_data_root_itself_is_refused():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "mounts": {"ro": ["/data/michael:/data"]}})
    assert "is data_root itself" in str(caught.value)


def test_a_mount_host_outside_data_root_is_refused():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "mounts": {"ro": ["/data/other:/data"]}})
    assert "is outside data_root" in str(caught.value)


def test_the_workdir_must_be_visible_through_a_mount():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "workdir": "/data/not-mounted"})
    assert "not visible through any mount" in str(caught.value)


@pytest.mark.parametrize("mounts, message", [
    ({"ro": ["/data/michael/x:/"]}, "mounting / is never allowed"),
    ({"ro": ["/data/michael/a:/x", "/data/michael/b:/x"]}, "share the container path /x"),
    ({"rw": ["/data/michael/x:relative"]}, "absolute server path"),
    ({"ro": "not-a-list"}, "must be a list"),
])
def test_mount_refusals(mounts, message):
    raw = {**DENSE, "mounts": mounts}
    with pytest.raises(project.ProjectError) as caught:
        project.normalize(raw)
    assert message in str(caught.value)


def test_no_mounts_at_all_is_refused():
    with pytest.raises(project.ProjectError) as caught:
        project.normalize({**DENSE, "mounts": {}})
    assert "never mounts data_root as a whole" in str(caught.value)


def test_mount_specs_refuse_anything_that_exposes_the_wakey_dir():
    wakey_dir = "/data/michael/wakeywakey"
    config = project.normalize(DENSE)
    specs = project.mount_specs(config, wakey_dir, "p311")
    assert [spec["mode"] for spec in specs] == ["ro", "ro", "ro", "rw"]
    exposed = project.normalize({**DENSE, "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
        "rw": ["/data/michael/wakeywakey/outputs:/data/out"]},
        "workdir": "/data/DenseAnalysis"})
    with pytest.raises(project.ProjectError) as caught:
        project.mount_specs(exposed, wakey_dir, "p311")
    assert "would expose the wakey dir" in str(caught.value)
    inside = project.normalize({**DENSE, "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
        "rw": ["/data/michael/wakeywakey/state:/data/state"]},
        "workdir": "/data/DenseAnalysis"})
    with pytest.raises(project.ProjectError):
        project.mount_specs(inside, wakey_dir, "p311")


@pytest.mark.parametrize("host,mode,message", [
    ("/data/michael/wakeywakey", "ro", "would expose the wakey dir"),
    ("/data/michael", "ro", "would expose the wakey dir"),
    ("/data/michael/wakeywakey/state", "ro", "would expose the wakey dir"),
    ("/data/michael/wakeywakey/state/jobs", "ro", "would expose the wakey dir"),
    ("/data/michael/wakeywakey/outputs", "ro", "would expose the wakey dir"),
    ("/data/michael/wakeywakey/mock", "rw", "only read-only"),
    ("/data/michael/wakeywakey/mock/code", "rw", "only read-only"),
])
def test_mount_guard_allows_only_read_only_wakey_mock(host, mode, message):
    wakey_dir = "/data/michael/wakeywakey"
    config = project.normalize(DENSE)
    config["mounts"]["ro"] = []
    config["mounts"]["rw"] = []
    config["mounts"]["rw_by_family"] = {}

    def put(path, as_mode):
        spec = {"host": path, "target": "/mock", "mode": as_mode}
        if as_mode == "ro":
            config["mounts"]["ro"].append(spec)
        elif as_mode == "rw":
            config["mounts"]["rw"].append(spec)
        else:
            config["mounts"]["rw_by_family"][as_mode] = [spec]

    put(host, mode)
    with pytest.raises(project.ProjectError, match=message):
        project.mount_specs(config, wakey_dir, "p311")


@pytest.mark.parametrize("host", [
    "/data/michael/wakeywakey/mock",
    "/data/michael/wakeywakey/mock/code",
    "/data/michael/wakeywakey/mock/out",
])
def test_mount_guard_allows_read_only_mock_subtree(host):
    wakey_dir = "/data/michael/wakeywakey"
    config = project.normalize(DENSE)
    config["mounts"]["ro"].append({"host": host, "target": "/mock", "mode": "ro"})
    specs = project.mount_specs(config, wakey_dir, "p311")
    assert {"host": host, "target": "/mock", "mode": "ro"} in specs


def test_mount_guard_refuses_a_read_write_by_family_mount_inside_mock():
    wakey_dir = "/data/michael/wakeywakey"
    config = project.normalize(DENSE)
    config["families"]["mock"] = {"timeout_min": 60, "output_gb": 1}
    config["mounts"]["rw_by_family"]["mock"] = [
        {"host": wakey_dir + "/mock/out", "target": "/mock/out", "mode": "rw"}]
    with pytest.raises(project.ProjectError, match="only read-only"):
        project.mount_specs(config, wakey_dir, "p311", "mock")


def test_rw_by_family_is_read_write_only_for_that_family():
    config = project.normalize(DENSE)
    warm = {spec["target"]: spec["mode"]
            for spec in project.mount_specs(config, "/data/michael/wakeywakey", "pop",
                                            "hf_cache")}
    assert warm["/hf"] == "rw"
    assert warm["/data/DenseAnalysis"] == "ro"
    cold = {spec["target"]: spec["mode"]
            for spec in project.mount_specs(config, "/data/michael/wakeywakey", "job")}
    assert cold["/hf"] == "ro"


def test_mount_specs_substitute_the_job_and_keep_argv_order():
    config = project.normalize({**DENSE, "outputs": ["/data/DenseAnalysis/outputs/{job}"],
                                "mounts": {"ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis"],
                                           "rw": ["/data/michael/DenseAnalysis/out/{job}:"
                                                  "/data/DenseAnalysis/out/{job}"]}})
    specs = project.mount_specs(config, "/data/michael/wakeywakey", "p311")
    assert specs[1] == {"host": "/data/michael/DenseAnalysis/out/p311",
                        "target": "/data/DenseAnalysis/out/p311", "mode": "rw"}


# ---------------------------------------------------------------------------
# docker argv
# ---------------------------------------------------------------------------

def test_docker_argv_is_exact_and_has_no_invented_caps():
    config = project.normalize({**DENSE, "env": {"HF_HOME": "/hf"},
                                "env_whitelist": ["HF_HOME"]})
    argv = project.docker_argv(config, ["python", "scripts/p311.py"], "p311", [2, 3],
                               "/data/michael/wakeywakey")
    assert argv == [
        "run", "-d", "--name", "dense_p311",
        "--label", "wakey.owner=michael", "--label", "wakey.project=dense",
        "--label", "wakey.job=p311",
        "--gpus", '"device=2,3"',
        "--pull=never",
        "-v", "/data/michael/DenseAnalysis:/data/DenseAnalysis:ro",
        "-v", "/data/michael/logicol:/data/logicol:ro",
        "-v", "/data/michael/.hf_cache:/hf:ro",
        "-v", "/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs:rw",
        "-w", "/data/DenseAnalysis",
        "-e", "HF_HOME=/hf",
        "9fc6ed1139f3", "python", "scripts/p311.py",
    ]
    assert "--cpus" not in argv and "--memory" not in argv
    cpu = project.docker_argv(config, ["python", "x.py"], "p311", [],
                              "/data/michael/wakeywakey")
    assert "--gpus" not in cpu


def test_measured_resource_caps_are_emitted_when_declared():
    config = project.normalize({**DENSE, "resources": {"cpus": "6", "memory": "48g",
                                                       "shm": "16g"}})
    argv = project.docker_argv(config, ["python", "x.py"], "p311", [], "/d/wakey")
    assert ["--cpus", "6"] == argv[argv.index("--cpus"):argv.index("--cpus") + 2]
    assert "--memory" in argv and "--shm-size" in argv


# ---------------------------------------------------------------------------
# plan-level GPU approval
# ---------------------------------------------------------------------------

COMMAND = ["python", "scripts/p179.py", "--tag", "e5base_s0"]


def test_cpu_only_needs_no_plan():
    config = project.normalize(DENSE)
    ok, reason = project.plan_check(config, COMMAND, [], "train_e5_base")
    assert ok and "no plan needed" in reason


def test_a_gpu_job_without_a_plan_is_refused():
    config = project.normalize(DENSE)
    ok, reason = project.plan_check(config, COMMAND, [0, 1], "train_e5_base")
    assert not ok
    assert "no approved plan" in reason
    assert "config sha256" in reason


def test_a_matching_plan_approves_and_a_changed_config_does_not():
    config = project.normalize(DENSE)
    approved = project.approve_plan(config, "train_e5_base", COMMAND, [0, 1],
                                    card_hours=23.1, seeds=[0, 1, 2], approved_by="user",
                                    approved_at="2026-12-11T03:00:00Z",
                                    approval_text="approved after shadow")
    assert approved["plans"]["train_e5_base"]["card_hours"] == 23.1
    ok, reason = project.plan_check(approved, COMMAND, [0, 1], "train_e5_base")
    assert ok and "approved by user" in reason
    changed = [*COMMAND, "--lr", "2e-5"]
    ok, reason = project.plan_check(approved, changed, [0, 1], "train_e5_base")
    assert not ok and "config changed" in reason
    ok, reason = project.plan_check(approved, COMMAND, [0, 1, 2], "train_e5_base")
    assert not ok and "config changed" in reason


def test_the_config_hash_covers_image_env_mounts_and_cards():
    config = project.normalize(DENSE)
    base = project.job_config_hash(config, COMMAND, [0, 1], "train_e5_base")
    assert base == project.job_config_hash(config, COMMAND, [1, 0], "train_e5_base")
    other = project.normalize({**DENSE, "env": {"HF_HUB_OFFLINE": "1"},
                               "env_whitelist": ["HF_HUB_OFFLINE"]})
    assert project.job_config_hash(other, COMMAND, [0, 1], "train_e5_base") != base


# ---------------------------------------------------------------------------
# files and the CLI
# ---------------------------------------------------------------------------

def test_save_load_and_the_cli_validate(tmp_path, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    text = json.loads(path.read_text(encoding="utf-8"))
    assert text["container"]["prefix"] == "dense_"
    assert text["families"]["train_e5_base"]["timeout_min"] == 960
    assert cli.main(["project", "validate", str(path)]) == 0
    captured = capsys.readouterr()
    assert "project: OK" in captured.out
    assert "container: dense_<job>" in captured.out
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert cli.main(["project", "validate", str(broken)]) == 2


def test_the_cli_sets_a_prefix_and_moves_the_old_one(tmp_path, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    assert cli.main(["project", "set", "container.prefix", "dense_v2_",
                     "--file", str(path)]) == 0
    saved = project.load(path)
    assert saved["container"]["prefix"] == "dense_v2_"
    assert r"^dense_(?P<job>[A-Za-z0-9_.-]+)$" in saved["container"]["legacy_patterns"]
    assert "container: dense_v2_<job>" in capsys.readouterr().out
    assert cli.main(["project", "set", "gpus.allowed", "0", "--file", str(path)]) == 2


def test_the_cli_records_a_plan_approval(tmp_path, capsys, monkeypatch):
    from wakey import cli

    monkeypatch.setenv("WAKEY_HOME", str(tmp_path / "wakey-home"))
    monkeypatch.setenv("DSH_SESSION_ID", "session-test-1")
    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(COMMAND), encoding="utf-8")
    code = cli.main(["project", "approve", "--family", "train_e5_base",
                     "--cmd-file", str(cmd), "--gpus", "0,1", "--card-hours", "23.1",
                     "--seeds", "0,1,2", "--approval-text", "approved: train e5-base",
                     "--file", str(path)])
    assert code == 0
    out = capsys.readouterr().out
    assert "config sha256" in out and "23.1 card-hours" in out
    assert "session session-test-1 recorded" in out
    saved = project.load(path)
    plan = saved["plans"]["train_e5_base"]
    assert plan["approval_text"] == "approved: train e5-base"
    assert plan["approved_by_session"] == "session-test-1"
    audit = (tmp_path / "wakey-home" / "audit.log").read_text(encoding="utf-8")
    assert "session=session-test-1 action=plan-approve target=family=train_e5_base" in audit
    assert "approved: train e5-base" in audit
    ok, reason = project.plan_check(saved, COMMAND, [0, 1], "train_e5_base")
    assert ok and "approved by user" in reason


def test_the_cli_refuses_an_approval_without_the_users_words(tmp_path, capsys):
    from wakey import cli

    path = tmp_path / project.FILE_NAME
    project.save(path, DENSE)
    cmd = tmp_path / "cmd.json"
    cmd.write_text(json.dumps(COMMAND), encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        cli.main(["project", "approve", "--family", "train_e5_base",
                  "--cmd-file", str(cmd), "--card-hours", "23.1", "--file", str(path)])
    assert caught.value.code == 2
    assert "--approval-text" in capsys.readouterr().err
    assert project.load(path)["plans"] == {}


MONITOR_CONFIG = dict(
    DENSE,
    monitor={"poll": 45, "exclude": ["ejpark_cl"], "cap_per_rule_per_hour": 5},
    migration={
        "plan_file": "/data/michael/runlogs/watcher.plan",
        "status_file": "/data/michael/runlogs/queue_status.tsv",
        "watcher_pid_file": "/data/michael/runlogs/watcher.pid",
        "heartbeat_file": "/data/michael/runlogs/watcher_heartbeat",
        "drained_file": "/data/michael/runlogs/watcher.drained",
        "queue_log_file": "/data/michael/runlogs/queue.log",
        "watcher_pattern": "queue_behind_e6.sh",
    },
)


def test_monitor_rules_derive_from_the_project_config_alone():
    from wakey import monitor

    cfg = project.normalize(MONITOR_CONFIG)
    prefix = cfg["container"]["prefix"]
    rules = project.monitor_rules(cfg)
    assert rules["project"] == "dense"
    assert rules["name_regex"].startswith("^(")
    assert "da_(?:" in rules["name_regex"]
    assert monitor.select_containers(["dense_a", "xxda_1", "da_b"], rules["name_regex"],
                                     rules["exclude"]) == ["dense_a", "da_b"]
    assert rules["exclude"] == ["ejpark_cl"]
    assert rules["poll"] == 45.0
    assert rules["cap_per_rule_per_hour"] == 5
    assert rules["container_to_job"] == f"strip prefix: {prefix}"
    assert rules["status_file"] == "/data/michael/runlogs/queue_status.tsv"
    assert rules["job_log_glob"] == "/data/michael/runlogs/jobs/{job}.log"
    watcher = rules["rules"]["watcher_dead"]
    assert watcher["pid_file"] == "/data/michael/runlogs/watcher.pid"
    assert watcher["heartbeat_file"] == "/data/michael/runlogs/watcher_heartbeat"
    assert watcher["drained_file"] == "/data/michael/runlogs/watcher.drained"
    assert watcher["queue_log_file"] == "/data/michael/runlogs/queue.log"
    assert watcher["process_pattern"] == "queue_behind_e6.sh"
    assert rules["rules"]["container_exited"]["enabled"] is True
    job = monitor.job_name_for(f"{prefix}grid_1e4", rules["container_to_job"])
    assert job == "grid_1e4"


def test_monitor_rules_keep_an_explicit_job_log_glob_and_rule_overrides():
    raw = dict(MONITOR_CONFIG)
    raw["migration"] = dict(raw["migration"], job_log_glob="/data/michael/runlogs/{job}.out")
    raw["rules"] = {"stall": {"enabled": False}, "queue_empty": {"enabled": True,
                                                                 "empty_min": 25}}
    cfg = project.normalize(raw)
    rules = project.monitor_rules(cfg)
    assert rules["job_log_glob"] == "/data/michael/runlogs/{job}.out"
    assert rules["rules"]["stall"]["enabled"] is False
    assert rules["rules"]["queue_empty"]["empty_min"] == 25.0
    assert project.monitor_rules(cfg, poll=5)["poll"] == 5.0


def test_source_has_no_hard_coded_container_prefixes():
    import re

    offenders = []
    root = Path(__file__).resolve().parents[1] / "src" / "wakey"
    for path in sorted(root.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for literal, pattern in (("da_", r"\bda_[a-z0-9]"),
                                 ("dense_", r"\bdense_"),
                                 ("wakey-michael-", r"wakey-michael-")):
            match = re.search(pattern, text)
            if match:
                offenders.append(f"{path.name}: {literal} at {match.start()}")
    assert offenders == []


def test_external_watcher_is_the_new_name_and_legacy_migration_is_still_read(tmp_path):
    legacy = project.normalize(DENSE)
    assert legacy["external_watcher"]["mode"] == "shadow"
    raw = {key: value for key, value in DENSE.items() if key != "migration"}
    raw["external_watcher"] = {
        "mode": "shadow", "status_file": "/runlogs/queue_status.tsv",
        "watcher_pid_file": "/runlogs/watcher.pid",
    }
    current = project.normalize(raw)
    assert current["external_watcher"]["status_file"] == "/runlogs/queue_status.tsv"
    assert current["external_watcher"] == current["migration"]
    assert project.watcher_list(current)[0]["watcher_pid_file"] == "/runlogs/watcher.pid"
    saved = project.save(tmp_path / "wakey.project.json", current)
    text = saved.read_text(encoding="utf-8")
    assert '"external_watcher"' in text and '"migration"' not in text
    loaded = project.load(saved)
    assert loaded["external_watcher"]["watcher_pid_file"] == "/runlogs/watcher.pid"


def test_watcher_is_optional_and_absent_adds_no_watcher_rules():
    raw = {key: value for key, value in DENSE.items() if key != "migration"}
    cfg = project.normalize(raw)
    assert cfg["external_watcher"]["watchers"] == []
    assert cfg["migration"]["watcher_glob"] == ""
    assert cfg["migration"]["cron_contains"] == ""
    assert project.watcher_list(cfg) == []
    rules = project.monitor_rules(cfg)
    assert rules["watcher_glob"] == ""
    assert rules["rules"]["watcher_dead"]["enabled"] is False
    assert rules["rules"]["watcher_dead"]["pid_file"] == ""
    assert rules["rules"]["container_exited"]["enabled"] is True
    assert "watcher_guard.sh" not in repr(rules).lower()


def test_monitor_target_is_not_dropped_by_normalization():
    cfg = project.normalize({**DENSE, "monitor": {
        "poll": 10, "target": "workspace:D:/workspace/wakey-mock",
        "cap_per_rule_per_hour": 3,
    }})
    assert cfg["monitor"]["target"] == "workspace:D:/workspace/wakey-mock"
    assert project.monitor_rules(cfg)["target"] == "workspace:D:/workspace/wakey-mock"


def test_monitor_rules_carry_the_project_wake_cap():
    cfg = project.normalize({**DENSE, "wake": {"cap_per_hour": 6}})
    assert project.monitor_rules(cfg)["wake_cap_per_hour"] == 6


def test_cpu_only_init_generates_no_watcher_and_accepts_no_gpus(tmp_path, monkeypatch, capsys):
    from wakey import cli, project_probe, remote

    monkeypatch.setattr(remote, "load_remotes", lambda: {"lab": {"ssh": "lab"}})
    monkeypatch.setattr(remote, "get", lambda name: {"ssh": "lab"})
    monkeypatch.setattr(project_probe, "probe", lambda shell, **kw: {
        "owner": "michael", "data_root": "/data/michael", "workdir": "/data/michael/cpu",
        "gpu_ids": [0, 1], "images": [], "image_rows": [], "workdir_exists": True,
        "probes": [],
    })
    monkeypatch.setattr(cli, "_project_shell", lambda record: lambda script: (0, "yes\n", ""))
    code = cli.main(["project", "init", "--project", "cpu", "--remote", "lab",
                     "--container-prefix", "cpu_", "--cpu-only", "--images",
                     "9fc6ed1139f3", "--mount-ro", "/data/michael/cpu", "--file",
                     str(tmp_path / "wakey.project.json")])
    assert code == 0
    cfg = project.load(tmp_path / "wakey.project.json")
    assert cfg["gpus"]["allowed"] == []
    assert cfg["gpus"]["max_concurrent"] == 1
    saved_text = (tmp_path / "wakey.project.json").read_text()
    assert json.loads(saved_text)["external_watcher"]["watchers"] == []
    assert "watcher_guard.sh" not in saved_text and "DenseAnalysis" not in saved_text
    assert project.watcher_list(cfg) == []
    out = capsys.readouterr().out
    assert "gpus: none" in out


def test_observe_init_writes_observe_only_config_without_remote_probe(
        tmp_path, monkeypatch, capsys):
    from wakey import cli, remote

    monkeypatch.setattr(remote, "load_remotes", lambda: {"lab": {"ssh": "lab"}})
    monkeypatch.setattr(remote, "get", lambda name: {"ssh": "lab"})

    def must_not_probe(*args, **kwargs):
        raise AssertionError("project init --observe must not probe the lab")

    monkeypatch.setattr(cli, "_project_shell", must_not_probe)
    monkeypatch.setattr("wakey.project_probe.probe", must_not_probe)
    path = tmp_path / "wakey.project.json"
    repo = str(tmp_path / "new-project")
    code = cli.main(["project", "init", "--observe", "--project", "newproj",
                     "--container-prefix", "newproj_", "--repo", repo, "--file", str(path),
                     "--workdir", "/mock"])
    assert code == 0
    cfg = project.load(path)
    assert cfg["project"] == "newproj"
    assert cfg["remote"] == "lab"
    assert cfg["target"] == f"workspace:{repo}"
    assert cfg["workdir"] == "/mock"
    assert cfg["permissions"] == {"submit": False}
    assert cfg["mounts"] == {"ro": [], "rw": [], "rw_by_family": {}}
    assert cfg["gpus"]["allowed"] == [] and cfg["gpus"]["max_concurrent"] == 0
    assert cfg["images"] == {"allow": [], "pull": "never"}
    assert cfg["plans"] == {}
    assert cfg["families"]["default"]["timeout_min"] == 10
    assert cfg["families"]["default"]["output_gb"] == 0.01
    assert cfg["families"]["default"]["max_concurrent"] == 1
    assert cfg["monitor"]["poll"] == 10
    assert cfg["rules"]["queue_empty"] == {"enabled": False}
    assert cfg["rules"]["stall"] == {"enabled": True, "stall_min": 30.0}
    assert cfg["rules"]["log_silent"] == {"enabled": True, "silent_min": 40.0}
    assert cfg["rules"]["early_error"] == {"enabled": True}
    assert cfg["rules"]["disk_low"] == {
        "enabled": True, "path": "/data/michael", "min_free_gb": 50.0}
    assert cfg["rules"]["eta_exceeded"] == {"enabled": False}
    effective = project.monitor_rules(cfg)
    assert effective["rules"]["stall"]["enabled"] is True
    assert effective["rules"]["log_silent"]["enabled"] is True
    assert effective["rules"]["early_error"]["enabled"] is True
    assert effective["rules"]["early_error"]["patterns"] == rules.DEFAULT_PATTERNS
    assert effective["rules"]["disk_low"]["enabled"] is True
    assert effective["rules"]["queue_empty"]["enabled"] is False
    assert effective["rules"]["eta_exceeded"]["enabled"] is False
    assert effective["rules"]["watcher_dead"]["enabled"] is False
    assert "permissions: submit disabled" in capsys.readouterr().out

    code = cli.main(["project", "init", "--observe", "--project", "newproj",
                     "--container-prefix", "newproj_", "--repo", repo, "--file",
                     str(path), "--force", "--images", "9fc6ed1139f3"])
    assert code == 2
    assert project.load(path)["images"]["allow"] == []


def test_progress_check_at_is_canonical_and_checkpoint_at_is_still_read(tmp_path):
    old = project.normalize({**DENSE, "families": {
        "qf": {"timeout_min": 120, "output_gb": 10, "checkpoint_at": 0.10}}})
    assert old["families"]["qf"]["progress_check_at"] == 0.10
    assert old["families"]["qf"]["checkpoint_at"] == 0.10
    new = project.normalize({**DENSE, "families": {
        "qf": {"timeout_min": 120, "output_gb": 10, "progress_check_at": 0.40}}})
    assert new["families"]["qf"]["progress_check_at"] == 0.40
    saved = project.save(tmp_path / "wakey.project.json", new)
    text = saved.read_text(encoding="utf-8")
    assert '"progress_check_at": 0.4' in text and '"checkpoint_at"' not in text
    loaded = project.load(saved)
    assert loaded["families"]["qf"]["progress_check_at"] == 0.40


def test_permissions_default_to_submit_and_old_operator_configs_keep_their_meaning():
    cfg = project.normalize(copy.deepcopy(DENSE))
    assert cfg["permissions"] == {"submit": True}
    assert project.submit_allowed(cfg) is True
    assert "permissions: submit allowed" in "\n".join(project.summary(cfg))


def test_observe_only_permissions_allow_a_config_without_mounts_gpus_or_images():
    raw = copy.deepcopy(DENSE)
    raw["mounts"] = {"ro": [], "rw": [], "rw_by_family": {}}
    raw["gpus"]["allowed"] = []
    raw["images"] = {"allow": []}
    raw["permissions"] = {"submit": False}
    cfg = project.normalize(raw)
    assert cfg["permissions"] == {"submit": False}
    assert project.submit_allowed(cfg) is False
    assert project.effective_gpus(cfg, [0, 1]) == []
    assert "permissions: submit disabled" in "\n".join(project.summary(cfg))


@pytest.mark.parametrize("permissions", ["nope", [], {"submit": "false"},
                                          {"submit": 0}, {"submit": True, "gpu": True}])
def test_permissions_reject_invalid_values_and_unknown_fields(permissions):
    raw = copy.deepcopy(DENSE)
    raw["permissions"] = permissions
    with pytest.raises(project.ProjectError, match="permissions"):
        project.normalize(raw)
