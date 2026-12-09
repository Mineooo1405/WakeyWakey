import pytest


@pytest.fixture()
def wakey_home(tmp_path, monkeypatch):
    home = tmp_path / "wakey-home"
    monkeypatch.setenv("WAKEY_HOME", str(home))
    return home
