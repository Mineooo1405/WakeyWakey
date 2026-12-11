"""The .trash helper container: what it may move, and what it refuses."""
from __future__ import annotations

import pytest

from wakey import project, trash


WAKEY_DIR = "/data/michael/wakeywakey"
TS = "20261211T031500Z"
DENSE = {
    "version": 2,
    "project": "dense",
    "owner": "michael",
    "data_root": "/data/michael",
    "workdir": "/data/DenseAnalysis",
    "container": {"prefix": "dense_"},
    "mounts": {
        "ro": ["/data/michael/DenseAnalysis:/data/DenseAnalysis",
               "/data/michael/logicol:/data/logicol"],
        "rw": ["/data/michael/DenseAnalysis/outputs:/data/DenseAnalysis/outputs"],
    },
    "gpus": {"allowed": [0, 1], "min_free_mib": 23000},
    "families": {"default": {"timeout_min": 60, "output_gb": 5}},
    "images": {"allow": ["9fc6ed1139f3"]},
    "inputs": [], "outputs": [],
}


def config(**patch):
    raw = dict(DENSE)
    raw.update(patch)
    return project.normalize(raw)


def test_a_path_inside_a_rw_mount_moves_into_the_project_trash():
    move = trash.plan(config(), "/data/michael/DenseAnalysis/outputs/phase7/run1",
                      ts=TS, wakey_dir=WAKEY_DIR)
    assert move["source"] == "/data/michael/DenseAnalysis/outputs/phase7/run1"
    assert move["target"] == "/data/michael/DenseAnalysis/.trash/%s/phase7/run1" % TS
    assert move["mount"] == "/data/michael/DenseAnalysis/outputs"


def test_the_helper_argv_is_one_labelled_run_rm_without_pull():
    argv = trash.helper_argv(config(), "/data/michael/DenseAnalysis/outputs/x.npy",
                             ts=TS, wakey_dir=WAKEY_DIR)
    assert argv[:3] == ["run", "--rm", "--name"]
    assert argv[3] == "dense_trash-%s" % TS
    assert "--label" in argv and "wakey.owner=michael" in argv
    assert "wakey.project=dense" in argv and "wakey.role=trash" in argv
    assert "--pull=never" in argv
    assert "-v" in argv and "/data/michael/DenseAnalysis/outputs:" \
        "/data/michael/DenseAnalysis/outputs:rw" in argv
    assert "/data/michael/logicol:/data/logicol:rw" not in argv  # not an rw mount
    assert argv[-3] == "sh" and argv[-2] == "-c"
    script = argv[-1]
    assert "mkdir -p /data/michael/DenseAnalysis/.trash/%s" % TS in script
    assert "mv -- /data/michael/DenseAnalysis/outputs/x.npy" in script
    assert script.count("mv --") == 1


def test_a_path_outside_the_rw_mounts_is_refused():
    for path in ("/data/michael/logicol/data/x.jsonl",      # read-only mount
                 "/data/michael/elsewhere/x",
                 "/data/michael/DenseAnalysis/outputs"):   # the mount root itself
        with pytest.raises(trash.TrashError):
            trash.plan(config(), path, ts=TS, wakey_dir=WAKEY_DIR)


def test_the_wakey_dir_is_never_moved():
    inside = "/data/michael/DenseAnalysis/wakey"
    with pytest.raises(trash.TrashError) as caught:
        trash.plan(config(), inside + "/state/audit.log", ts=TS, wakey_dir=inside)
    assert "wakey dir" in str(caught.value)
    with pytest.raises(trash.TrashError):
        trash.plan(config(), "/data/michael/DenseAnalysis", ts=TS, wakey_dir=inside)


def test_a_destination_outside_trash_is_refused():
    with pytest.raises(trash.TrashError) as caught:
        trash.plan(config(), "/data/michael/DenseAnalysis/outputs/x",
                   ts=TS, wakey_dir=WAKEY_DIR, dest="/data/michael/DenseAnalysis/outputs/x2")
    assert "must be under" in str(caught.value)
    with pytest.raises(trash.TrashError):
        trash.plan(config(), "/data/michael/DenseAnalysis/outputs/x", ts=TS,
                   wakey_dir=WAKEY_DIR, dest="/data/michael/DenseAnalysis/.trash")
    with pytest.raises(trash.TrashError):
        trash.plan(config(), "/data/michael/DenseAnalysis/outputs/x", ts=TS,
                   wakey_dir=WAKEY_DIR,
                   dest="/data/michael/DenseAnalysis/.trash/%s/../../etc/x" % TS)


def test_a_path_with_control_characters_or_a_bad_timestamp_is_refused():
    with pytest.raises(trash.TrashError):
        trash.plan(config(), "/data/michael/DenseAnalysis/outputs/a\nb", ts=TS,
                   wakey_dir=WAKEY_DIR)
    with pytest.raises(trash.TrashError):
        trash.plan(config(), "/data/michael/DenseAnalysis/outputs/a", ts="../escape",
                   wakey_dir=WAKEY_DIR)


def test_run_reports_the_shell_result():
    seen = {}

    def shell(script):
        seen["script"] = script
        return (0, "", "")

    result = trash.run(shell, config(), "/data/michael/DenseAnalysis/outputs/x",
                       ts=TS, wakey_dir=WAKEY_DIR)
    assert result["ok"] is True
    assert result["command"].startswith("docker run --rm --name dense_trash-")
    assert seen["script"] == result["command"]
