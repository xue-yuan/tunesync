import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Never touch the real ~/.tunesync from tests."""
    home = tmp_path / "home"
    monkeypatch.setenv("TUNESYNC_HOME", str(home))
    return home


@pytest.fixture
def anyio_backend():
    return "asyncio"
