import pytest


@pytest.fixture(autouse=True)
def _empty_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """HOME is an empty directory, so the `~` paths of a default kb.toml never reach this
    machine's own ~/.claude, ~/.codex or ~/.session-browser."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
