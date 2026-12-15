import pytest


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADEFORGE_DB", str(tmp_path / "data.sqlite3"))
    monkeypatch.setenv("TRADEFORGE_KEY", str(tmp_path / "installation.key"))
