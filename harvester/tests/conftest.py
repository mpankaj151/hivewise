from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hivewise_core.config import CONFIG_FILENAME, build_embedder, load_config
from hivewise_core.records import Person
from hivewise_harvester.cli import app
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn


@pytest.fixture(autouse=True)
def _empty_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """HOME is an empty directory, so the `~` paths of a default kb.toml never reach this
    machine's own ~/.claude, ~/.codex or ~/.session-browser."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def _kb_init(directory: Path) -> None:
    result = CliRunner().invoke(app, ["init", "--dir", str(directory)])
    assert result.exit_code == 0, result.output


@pytest.fixture
def adapter_dir(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """A directory `kb init` set up, on the store `request.param` names, "sqlite" or
    "postgres": `@pytest.mark.parametrize("adapter_dir", ["sqlite", "postgres"],
    indirect=True)`.

    For "postgres" the test skips without HIVEWISE_PG_DSN and otherwise runs in a fresh schema
    whose DSN it finds in HIVEWISE_PG_DSN. kb.toml's adapter is rewritten to "postgres", and
    the `[solo]` person is put into the schema, standing in for that person's sign-in. It is
    put through a short-lived store embedding with the embedder kb.toml builds: the schema's
    first open fixes its embedding model and dimension, so any other would make every later
    `kb` command raise EmbedderMismatch.
    """
    if request.param == "sqlite":
        _kb_init(tmp_path)
        yield tmp_path
        return
    with fresh_schema(require_dsn()) as schema_dsn:
        monkeypatch.setenv("HIVEWISE_PG_DSN", schema_dsn)
        _kb_init(tmp_path)
        path = tmp_path / CONFIG_FILENAME
        text = path.read_text()
        assert 'adapter = "sqlite"' in text
        path.write_text(text.replace('adapter = "sqlite"', 'adapter = "postgres"'))
        store = PgStore(schema_dsn, build_embedder(load_config(tmp_path).models.embed))
        try:
            person = Person.build(person_id="solo", display_name="Me", admin=True)
            store.put_person(person, actor="solo")
        finally:
            store.close()
        yield tmp_path
