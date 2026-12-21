"""The built wakey.pyz must accept exactly the argv the laptop generates (S5).

A real parser mismatch (``--interval`` vs ``--poll``) only shows up on the
server; this test runs the pyz itself with the argv that ``remote.py`` and the
plugin build, and checks what it routes to.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from wakey import remote

REPO = Path(__file__).resolve().parents[1]

DRIVER = textwrap.dedent("""
    import contextlib
    import io
    import json
    import sys

    sys.path.insert(0, sys.argv[1])
    import wakey.cli as cli
    from wakey import digest as digest_mod
    from wakey import docker as docker_mod
    from wakey import stream as stream_mod
    from wakey import monitor as monitor_mod
    from wakey import supervisor as supervisor_mod

    calls = []

    def fake_start(argv, **kw):
        calls.append({"kind": "run", "argv": list(argv), "kw": kw})
        return {"job_id": "j-run", "log": "/tmp/log"}

    def fake_container(container, **kw):
        calls.append({"kind": "watch", "container": container, "kw": kw})
        return __import__("pathlib").Path("/tmp/container-job")

    def fake_supervise(directory):
        return 0

    def fake_remove(name):
        calls.append({"kind": "docker-rm", "name": name})
        return True

    def fake_follow(after, **kw):
        calls.append({"kind": "stream", "after": after, "kw": kw})
        return 0

    def fake_build(directory):
        return {"job": {}}

    def fake_monitor(ref, **kw):
        calls.append({"kind": "monitor", "ref": ref, "kw": kw})
        return 0

    supervisor_mod.start_job = fake_start
    supervisor_mod.make_container_job = fake_container
    supervisor_mod.supervise_container = fake_supervise
    docker_mod.remove = fake_remove
    stream_mod.follow = fake_follow
    digest_mod.build_digest = fake_build
    digest_mod.render_digest = lambda digest: "digest"
    monitor_mod.run = fake_monitor

    for raw in sys.stdin.read().splitlines():
        if not raw.strip():
            continue
        argv = json.loads(raw)
        calls.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                code = cli.main(argv)
            except SystemExit as err:
                code = err.code
        print(json.dumps({"code": code, "calls": calls}))
""")


def _build_pyz(tmp_path: Path) -> Path:
    # Never rebuild over dist/wakey.pyz here: doctor compares that artifact
    # with the lab copy, and a test run must not make them look different.
    pyz = tmp_path / "wakey.pyz"
    work = tmp_path / "build"
    subprocess.run([sys.executable, str(REPO / "scripts" / "build_pyz.py"),
                    "--out", str(pyz), "--work", str(work)],
                   cwd=REPO, check=True, capture_output=True, text=True)
    assert pyz.is_file()
    return pyz


def test_pyz_accepts_the_exact_laptop_argv(tmp_path):
    pyz = _build_pyz(tmp_path)
    assert pyz != REPO / "dist" / "wakey.pyz"
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER, encoding="utf-8")

    run_argv = remote.run_args(["sh", "-c", "sleep 1"], job_name="j",
                               session="s1", cwd="/tmp")
    watch_argv = ["watch", *remote.watch_server_args("wakey-michael-x", "w"),
                  "--session", "s1"]
    monitor_argv = remote.monitor_args(
        "m-20261210-120000-abcd", name_regex="^da_", exclude=["ejpark_cl"],
        empty_min=10, stall_min=30, poll=60, target="da_orchestrator", project="dense",
        rules_path="/data/michael/wakeywakey/state/rules/dense.json")
    cases = [run_argv, watch_argv, remote.stream_once_args(3),
             ["docker", "rm", "--name", "wakey-michael-x"],
             monitor_argv]
    (tmp_path / "home").mkdir()
    env = {"WAKEY_HOME": str(tmp_path / "home"), "DSH_SESSION_ID": "s1",
           # the parser is under test, not the server guard: keep it inactive
           "WAKEY_SERVER": "0",
           "TEMP": str(REPO / ".tmp"), "TMP": str(REPO / ".tmp")}
    import os

    full_env = {**os.environ, **env}
    result = subprocess.run(
        [sys.executable, str(driver), str(pyz)],
        input="\n".join(json.dumps(case) for case in cases),
        capture_output=True, text=True, env=full_env, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    outputs = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(outputs) == 5, result.stdout

    run = outputs[0]
    assert run["code"] == 0 and run["calls"][0]["kind"] == "run"
    assert run["calls"][0]["argv"] == ["sh", "-c", "sleep 1"]
    assert run["calls"][0]["kw"]["name"] == "j"
    assert run["calls"][0]["kw"]["session"] == "s1"
    assert run["calls"][0]["kw"]["cwd"] == "/tmp"

    watch = outputs[1]
    assert watch["calls"][0] == {"kind": "watch", "container": "wakey-michael-x",
                                 "kw": {"name": "w", "stall_min": 10.0,
                                        "timeout_s": 0.0, "session": "s1"}}

    stream = outputs[2]
    assert stream["calls"][0]["kind"] == "stream"
    assert stream["calls"][0]["after"] == 3
    assert stream["calls"][0]["kw"]["once"] is True
    assert stream["calls"][0]["kw"]["client_host"] == remote.CLIENT_HOST

    docker = outputs[3]
    assert docker["calls"] == [{"kind": "docker-rm", "name": "wakey-michael-x"}]

    monitor = outputs[4]
    assert monitor["code"] == 0 and monitor["calls"][0]["kind"] == "monitor"
    assert monitor["calls"][0]["ref"] == "m-20261210-120000-abcd"
    assert monitor["calls"][0]["kw"] == {"name_regex": "^da_", "exclude": ["ejpark_cl"],
                                         "empty_min": 10.0, "stall_min": 30.0,
                                         "poll": 60.0, "target": "da_orchestrator",
                                         "project": "dense", "rules_path":
                                         "/data/michael/wakeywakey/state/rules/dense.json"}


def test_a_server_run_pins_itself_to_a_copy_of_the_archive(tmp_path):
    """`python wakey.pyz …` with WAKEY_SERVER=1 must re-exec from wakey-<sha12>.pyz.

    The upload rewrites wakey.pyz in place; a live process reading that path with
    zipimport could import a mix of two builds.  The copy makes the bytes stable.
    """
    import hashlib

    pyz = _build_pyz(tmp_path)
    directory = tmp_path / "home"
    directory.mkdir()
    env = {**os.environ, "WAKEY_SERVER": "1", "WAKEY_DIR": str(directory),
           "WAKEY_HOME": str(tmp_path / "state")}
    result = subprocess.run([sys.executable, str(pyz), "--version"], env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    digest = hashlib.sha256(pyz.read_bytes()).hexdigest()
    pinned = directory / f"wakey-{digest[:12]}.pyz"
    assert pinned.is_file()
    assert pinned.read_bytes() == pyz.read_bytes()
    again = subprocess.run([sys.executable, str(pyz), "--version"], env=env,
                           capture_output=True, text=True, timeout=120)
    assert again.returncode == 0
    assert sorted(path.name for path in directory.glob("wakey-*.pyz")) == [pinned.name]


def test_pyz_tests_leave_dist_untouched(tmp_path):
    dist = REPO / "dist" / "wakey.pyz"
    before = dist.read_bytes() if dist.is_file() else None
    built = _build_pyz(tmp_path)
    assert built.is_file()
    after = dist.read_bytes() if dist.is_file() else None
    assert after == before
