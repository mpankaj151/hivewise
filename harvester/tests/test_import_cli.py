"""`kb import PATH --restore` (user decisions U-1 and U-2): an operator archive restored, as
exported, into a store that holds nothing yet, under the KB secret the variable `[store]
secret_env` names; it opens no Solo, so an empty team schema takes it too.

`kb import PATH` without `--restore`: any archive's live claims queued for the importer's
review, printing counts only, never a claim.

`kb import --pre-team`: a member's pre-team local items requeued for review, to be pushed
signed; `--restore`, `--scope` and `--pre-team` do not combine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hivewise_core.config import CONFIG_FILENAME, build_embedder, default_config_toml, load_config
from hivewise_core.ingest_context import INGEST_READER, tombstoned
from hivewise_core.portable import claims
from hivewise_core.records import Person
from hivewise_core.schema import LIVE_STATUSES, Item
from hivewise_core.store import Reader, StoreSnapshot
from hivewise_core.testing.portability import assert_restored
from hivewise_harvester.cli import app
from hivewise_harvester.solo import (
    open_solo,
    open_store,
    rewrite_solo_identity,
    set_team_server_url,
)
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn

runner = CliRunner()

PERSON = "01ARZ3NDEKTSV4RRFFQ69G5FAV"

KEPT = ("Deploys happen on Tuesday.", "The release train leaves on Thursday.")
FORGOTTEN = "The staging database is rebuilt every Friday."


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def _init(directory: Path) -> str:
    code, out = run("init", "--dir", str(directory))
    assert code == 0, out
    return str(directory)


def _added(claim: str, d: str) -> str:
    code, out = run("add", claim, "--dir", d)
    assert code == 0 and out.startswith("added "), out
    return out.split()[1]


def _held(directory: Path, item_id: str) -> Item:
    solo = open_solo(directory)
    try:
        item = solo.store.get(item_id, INGEST_READER)
    finally:
        solo.store.close()
    assert item is not None
    return item


def _exported_with(tmp_path: Path) -> tuple[Path, Path, Item]:
    """An archive of a kb holding two added claims and one forgotten, its secret file, and
    the forgotten item as it was stored."""
    d = _init(tmp_path / "source")
    for claim in KEPT:
        _added(claim, d)
    forgotten_id = _added(FORGOTTEN, d)
    forgotten = _held(tmp_path / "source", forgotten_id)
    code, out = run("forget", forgotten_id, "--dir", d)
    assert code == 0, out
    archive, secret = tmp_path / "archive", tmp_path / "secret"
    code, out = run("export", "--out", str(archive), "--secret-out", str(secret), "--dir", d)
    assert code == 0, out
    return archive, secret, forgotten


def _exported(tmp_path: Path) -> tuple[Path, Path]:
    archive, secret, _ = _exported_with(tmp_path)
    return archive, secret


def _set_secret(
    monkeypatch: pytest.MonkeyPatch, value: str, name: str = "HIVEWISE_KB_SECRET"
) -> None:
    __tracebackhide__ = True
    monkeypatch.setenv(name, value)


def _leaks(out: str, secret_file: Path) -> bool:
    """Whether `out` holds the secret the file holds; no caller's local holds the secret."""
    __tracebackhide__ = True
    return secret_file.read_text().strip() in out


def _item_count(directory: Path) -> int:
    solo = open_solo(directory)
    try:
        return len(solo.store.list_items(INGEST_READER, statuses=LIVE_STATUSES))
    finally:
        solo.store.close()


def test_restore_into_a_fresh_install_is_lossless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, secret = _exported(tmp_path)
    t = _init(tmp_path / "target")
    _set_secret(monkeypatch, secret.read_text().strip())
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = _leaks(out, secret)
    assert not leaked
    assert code == 0, out
    assert out.splitlines()[0].startswith("restored 2 items and ")
    assert "unset HIVEWISE_KB_SECRET and delete the secret file" in out.splitlines()
    for claim in KEPT:
        code, out = run("search", claim, "--dir", t)
        assert code == 0 and claim in out, out
    # The restored tombstone still blocks: the target's secret is the source's.
    code, out = run("add", FORGOTTEN, "--dir", t)
    assert code == 2, out


def _snapshot(directory: Path) -> StoreSnapshot:
    """The snapshot of the store `directory`'s kb.toml names, opened without a Solo, so the
    read writes nothing."""
    store = open_store(load_config(directory), directory)
    try:
        return store.snapshot()
    finally:
        store.close()


def _populate(d: str) -> tuple[Path, Path]:
    """Add the kept claims and one forgotten to the install at `d`, then `kb export` it;
    the archive and its secret file, beside the install."""
    for claim in KEPT:
        _added(claim, d)
    code, out = run("forget", _added(FORGOTTEN, d), "--dir", d)
    assert code == 0, out
    archive, secret = Path(f"{d}.archive"), Path(f"{d}.secret")
    code, out = run("export", "--out", str(archive), "--secret-out", str(secret), "--dir", d)
    assert code == 0, out
    return archive, secret


def _assert_cli_round_trip(
    source: Path, archive: Path, secret: Path, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`kb import --restore` of `source`'s archive into the fresh install `target` restores
    `source`'s store field by field, as it stood when `kb export` snapshotted it."""
    exported = _snapshot(source)
    # `kb export` writes its `export` row after the archive, so the archive never holds it.
    assert exported.audit[-1].action == "export"
    exported = exported.model_copy(update={"audit": exported.audit[:-1]})
    # The forgotten claim is gone, and its tombstones travel.
    assert len(exported.items) == len(KEPT) and exported.tombstones != []
    fresh = _snapshot(target)  # what kb init wrote: audit rows and the device key
    _set_secret(monkeypatch, secret.read_text().strip())
    code, out = run("import", str(archive), "--restore", "--dir", str(target))
    leaked = _leaks(out, secret)
    assert not leaked
    assert code == 0, out
    store = open_store(load_config(target), target)
    try:
        assert_restored(exported, store, before=len(fresh.audit), extra_keys=fresh.keys)
    finally:
        store.close()


def test_the_cli_round_trip_restores_every_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, secret = _populate(_init(tmp_path / "source"))
    target = tmp_path / "target"
    _init(target)
    _assert_cli_round_trip(tmp_path / "source", archive, secret, target, monkeypatch)


def test_the_cli_round_trip_from_postgres_restores_every_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with fresh_schema(require_dsn()) as dsn:
        monkeypatch.setenv("HIVEWISE_PG_DSN", dsn)
        source = tmp_path / "source"
        _init(source)
        path = source / CONFIG_FILENAME
        text = path.read_text()
        assert 'adapter = "sqlite"' in text
        path.write_text(text.replace('adapter = "sqlite"', 'adapter = "postgres"'))
        # The [solo] person's sign-in, as the adapter_dir fixture stands in for it, through
        # the embedder kb.toml builds, which the schema's first open fixes.
        store = PgStore(dsn, build_embedder(load_config(source).models.embed))
        try:
            store.put_person(
                Person.build(person_id="solo", display_name="Me", admin=True), actor="solo"
            )
        finally:
            store.close()
        archive, secret = _populate(str(source))
        target = tmp_path / "target"
        _init(target)
        _assert_cli_round_trip(source, archive, secret, target, monkeypatch)


def test_restore_into_an_empty_postgres_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, secret, forgotten = _exported_with(tmp_path)
    with fresh_schema(require_dsn()) as dsn:
        monkeypatch.setenv("HIVEWISE_PG_DSN", dsn)
        d = tmp_path / "team"
        d.mkdir()
        text = default_config_toml()
        assert 'adapter = "sqlite"' in text
        (d / CONFIG_FILENAME).write_text(text.replace('adapter = "sqlite"', 'adapter = "postgres"'))
        _set_secret(monkeypatch, secret.read_text().strip())
        code, out = run("import", str(archive), "--restore", "--dir", str(d))
        leaked = _leaks(out, secret)
        assert not leaked
        assert code == 0, out
        assert out.splitlines()[0].startswith("restored 2 items and ")
        store = PgStore(dsn, build_embedder(load_config(d).models.embed))
        try:
            items = store.list_items(Reader(person_id="x", scopes=None), statuses=LIVE_STATUSES)
            assert sorted(item.core.claim for item in items) == sorted(KEPT)
            assert tombstoned(store, forgotten)
        finally:
            store.close()


def test_restore_needs_the_secret_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive, _ = _exported(tmp_path)
    t = _init(tmp_path / "target")
    monkeypatch.delenv("HIVEWISE_KB_SECRET", raising=False)
    code, out = run("import", str(archive), "--restore", "--dir", t)
    assert (code, out) == (1, "HIVEWISE_KB_SECRET is not set\n")
    wrong = "cd" * 32
    _set_secret(monkeypatch, wrong)
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = wrong in out
    assert not leaked
    assert (code, out) == (1, "the archive does not verify under this KB secret\n")
    code, out = run("search", KEPT[0], "--dir", t)
    assert (code, out) == (0, "no results\n")


def test_a_secret_with_a_trailing_newline_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, secret = _exported(tmp_path)
    t = _init(tmp_path / "target")
    _set_secret(monkeypatch, secret.read_text())  # the newline kept
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = _leaks(out, secret)
    assert not leaked
    assert code == 0, out


def test_a_second_restore_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive, secret = _exported(tmp_path)
    t = _init(tmp_path / "target")
    _set_secret(monkeypatch, secret.read_text().strip())
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = _leaks(out, secret)
    assert not leaked
    assert code == 0, out
    before = _item_count(tmp_path / "target")
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = _leaks(out, secret)
    assert not leaked
    assert (code, len(out.splitlines())) == (1, 1), out
    assert _item_count(tmp_path / "target") == before == 2


def test_restore_reads_the_variable_the_store_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, secret = _exported(tmp_path)
    t = _init(tmp_path / "target")
    path = tmp_path / "target" / CONFIG_FILENAME
    text = path.read_text()
    assert 'secret_env = "HIVEWISE_KB_SECRET"' in text
    path.write_text(
        text.replace('secret_env = "HIVEWISE_KB_SECRET"', 'secret_env = "TEAM_KB_SECRET"')
    )
    monkeypatch.delenv("TEAM_KB_SECRET", raising=False)
    _set_secret(monkeypatch, secret.read_text().strip())
    code, out = run("import", str(archive), "--restore", "--dir", t)
    assert (code, out) == (1, "TEAM_KB_SECRET is not set\n")
    monkeypatch.delenv("HIVEWISE_KB_SECRET")
    _set_secret(monkeypatch, secret.read_text().strip(), "TEAM_KB_SECRET")
    code, out = run("import", str(archive), "--restore", "--dir", t)
    leaked = _leaks(out, secret)
    assert not leaked
    assert code == 0, out
    assert "unset TEAM_KB_SECRET and delete the secret file" in out.splitlines()


def _queue(directory: Path) -> list[Item]:
    solo = open_solo(directory)
    try:
        return solo.store.list_candidates(solo.person_id)
    finally:
        solo.store.close()


def test_import_queues_claims_for_review_and_prints_no_claim(tmp_path: Path) -> None:
    claim = "Zebulon rollbacks need a ticket."
    source = _init(tmp_path / "source")
    _added(claim, source)
    archive = tmp_path / "archive"
    code, out = run("export", "--out", str(archive), "--dir", source)
    assert code == 0, out
    t = _init(tmp_path / "target")

    code, out = run("import", "--scope", "team:platform\n", str(archive), "--dir", t)
    assert (code, out) == (2, "--scope is not a scope\n")
    assert _queue(tmp_path / "target") == []

    code, out = run("import", str(archive), "--dir", t)
    leaked = "Zebulon" in out
    assert not leaked
    assert code == 0, out
    assert out.splitlines() == [
        "queued 1 for review (0 flagged); 0 already present, 0 blocked, "
        "0 not importable, 0 refused",
        "run kb review",
    ]
    [candidate] = _queue(tmp_path / "target")
    code, shown = run("review", "show", candidate.core.id, "--dir", t)
    assert code == 0 and claim in shown, shown  # the positive control
    code, found = run("search", "Zebulon", "--dir", t)
    assert (code, found) == (0, "no results\n")
    code, accepted = run("review", "accept", candidate.core.id, "--dir", t)
    assert code == 0, accepted
    code, found = run("search", "Zebulon", "--dir", t)
    assert code == 0 and claim in found, found

    code, out = run("import", str(archive), "--json", "--dir", t)
    leaked = "Zebulon" in out
    assert not leaked
    assert code == 0, out
    assert json.loads(out) == {
        "queued": [],
        "flagged": 0,
        "present": 1,
        "blocked": 0,
        "skipped": 0,
        "refused": 0,
        "stopped": None,
    }


def test_import_says_when_it_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _init(tmp_path / "source")
    for claim in KEPT:
        _added(claim, source)
    archive = tmp_path / "archive"
    code, out = run("export", "--out", str(archive), "--dir", source)
    assert code == 0, out
    t = _init(tmp_path / "target")
    monkeypatch.setattr(claims, "MAX_IMPORT_ITEMS", 1)
    code, out = run("import", str(archive), "--dir", t)
    assert code == 0, out
    assert out.splitlines() == [
        "queued 1 for review (0 flagged); 0 already present, 0 blocked, "
        "0 not importable, 0 refused",
        "stopped: limit; run kb import again",
        "run kb review",
    ]


def test_import_refuses_what_is_not_an_archive(tmp_path: Path) -> None:
    t = _init(tmp_path / "target")
    code, out = run("import", str(tmp_path / "archive"), "--dir", t)
    assert (code, out) == (1, "not a hivewise export\n")
    code, out = run("import", "--dir", t)
    assert (code, out) == (2, "kb import takes a path, or --pre-team\n")
    code, out = run("import", "--restore", "--dir", t)
    assert (code, out) == (2, "kb import --restore takes a path\n")


def test_import_pre_team_requeues_and_says_what_stays(tmp_path: Path) -> None:
    d = _init(tmp_path)
    ids = sorted(_added(claim, d) for claim in KEPT)
    code, out = run("import", "--pre-team", "--dir", d)
    assert (code, out) == (1, "kb import --pre-team needs [team] server_url and a local store\n")
    set_team_server_url(tmp_path, "http://kb.test")
    rewrite_solo_identity(tmp_path, PERSON, "Alice")

    code, out = run("import", "--pre-team", str(tmp_path / "archive"), "--dir", d)
    assert (code, out) == (2, "kb import --pre-team takes no path\n")
    code, out = run("import", "--dir", d)
    assert (code, out) == (2, "kb import takes a path, or --pre-team\n")
    assert _queue(tmp_path) == []

    code, out = run("import", "--pre-team", "--dir", d)
    leaked = any(claim in out for claim in KEPT)
    assert not leaked
    assert (code, out.splitlines()) == (
        0,
        ["requeued 2 local items for review; 0 stay on this machine", "run kb review"],
    )
    assert sorted(item.core.id for item in _queue(tmp_path)) == ids
    for item_id in ids:
        code, shown = run("review", "show", item_id, "--dir", d)
        assert code == 0 and any(claim in shown for claim in KEPT), shown  # the positive control

    code, out = run("import", "--pre-team", "--json", "--dir", d)
    assert (code, json.loads(out)) == (0, {"requeued": [], "kept": 0})


@pytest.mark.parametrize(
    "flags",
    [
        ("--restore", "--scope", "team:platform"),
        ("--restore", "--pre-team"),
        ("--pre-team", "--scope", "team:platform"),
        ("--restore", "--pre-team", "--scope", "team:platform"),
    ],
)
def test_restore_scope_and_pre_team_do_not_combine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    d = _init(tmp_path / "target")
    archive, _ = _exported(tmp_path)
    monkeypatch.delenv("HIVEWISE_KB_SECRET", raising=False)  # nothing is read before the check
    code, out = run("import", *flags, str(archive), "--dir", d)
    assert (code, out) == (2, "kb import: --restore, --scope and --pre-team do not combine\n")
    assert _queue(tmp_path / "target") == [] and _item_count(tmp_path / "target") == 0
