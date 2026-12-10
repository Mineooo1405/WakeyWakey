"""The zipapp build stamps the server-guard flag (S4b fix 3)."""
from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path


def _load_build_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "build_pyz.py"
    spec = importlib.util.spec_from_file_location("wakey_build_pyz", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_build_defaults_to_server_guard(tmp_path):
    module = _load_build_module()
    target = module.build(tmp_path / "guarded.pyz", guard=True, work=tmp_path / "work")
    with zipfile.ZipFile(target) as archive:
        flag = archive.read("wakey/_build.py").decode()
    assert "DEFAULT_SERVER_GUARD = True" in flag


def test_no_server_guard_flag_disables(tmp_path):
    module = _load_build_module()
    target = module.build(tmp_path / "plain.pyz", guard=False, work=tmp_path / "work2")
    with zipfile.ZipFile(target) as archive:
        flag = archive.read("wakey/_build.py").decode()
    assert "DEFAULT_SERVER_GUARD = False" in flag
