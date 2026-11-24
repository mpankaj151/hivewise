"""The operator export and its restore: only an admin exports, an archive is private and holds
no secret, a restore needs a MAC that verifies under the KB secret it is given, and it refuses a
damaged or unsafe archive, or a target that holds something, before any write."""

from __future__ import annotations

import hmac
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hivewise_core.errors import NotAuthorised, PortableError, StoreError
from hivewise_core.ingest_context import tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable import layout
from hivewise_core.portable.archive import ExportReport, export_store, restore_store
from hivewise_core.portable.layout import (
    MANIFEST,
    Manifest,
    file_hashes,
    item_paths,
    manifest_mac,
    read_manifest,
    read_tree,
    record_json,
    snapshot_from,
    tree_files,
)
from hivewise_core.schema import Status
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE_PERSON, FakeClock, team_graph
from hivewise_core.testing.portability import assert_restored, forgotten_claim, seed_everything
from hivewise_sqlite.store import SqliteStore

# Claims seed_everything writes.
_A = "Deploys are tagged on Monday."
_R = "The old VPN is still in use."


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def source(clock: FakeClock) -> Iterator[Store]:
    store = MemoryStore(FakeEmbedder(16), clock=clock)
    seed_everything(store, clock)
    yield store
    store.close()


@pytest.fixture(params=["memory", "sqlite"])
def target(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    made: Store
    if request.param == "memory":
        made = MemoryStore(FakeEmbedder(16), clock=clock)
    else:
        made = SqliteStore(":memory:", FakeEmbedder(16), clock=clock)
    yield made
    made.close()


def _secret(store: Store) -> str:
    """The store's KB secret."""
    __tracebackhide__ = True
    return store.get_meta().secret


def _export(store: Store, out: Path, clock: FakeClock, runner: str = "p0") -> ExportReport:
    return export_store(store, out, runner=runner, graph=team_graph(), now=clock.now)


def _write_manifest(root: Path, manifest: Manifest) -> None:
    (root / MANIFEST).write_text(record_json(manifest))


def _rehashed(root: Path) -> Manifest:
    """The archive's manifest with every file's hash recomputed from disk, `check` kept."""
    manifest = read_manifest(root)
    files = {path: (root / path).read_text() for path in manifest.files}
    return manifest.model_copy(update={"files": file_hashes(files)})


def _resealed(root: Path, source: Store, **changes: Any) -> None:
    """Rewrite the archive's manifest with `changes` and its file hashes recomputed from disk,
    MACed again under the source's KB secret, so only the fault a test plants refuses it."""
    __tracebackhide__ = True
    manifest = _rehashed(root).model_copy(update={**changes, "check": None})
    _write_manifest(
        root, manifest.model_copy(update={"check": manifest_mac(_secret(source), manifest)})
    )


def _edit_item(root: Path, claim: str, edit: Callable[[dict[str, Any]], None]) -> None:
    """Rewrite, through `edit`, the front matter of the item file that holds `claim`."""
    for path in item_paths(read_manifest(root).files):
        lines = (root / path).read_text().split("\n")
        if json.loads(lines[-3]) == claim:
            front = json.loads("\n".join(lines[1:-5]))
            edit(front)
            lines[1:-5] = [json.dumps(front, ensure_ascii=True, sort_keys=True, indent=2)]
            (root / path).write_text("\n".join(lines))
            return
    raise AssertionError("no item file holds the claim")


def _copy(out: Path, tmp_path: Path, name: str) -> Path:
    copy = tmp_path / name
    shutil.copytree(out, copy)
    return copy


# --- export --------------------------------------------------------------------------------


def test_only_an_admin_exports(source: Store, tmp_path: Path, clock: FakeClock) -> None:
    out = tmp_path / "out"
    before = len(source.query_audit())
    with pytest.raises(NotAuthorised, match="^only an admin exports a whole store$"):
        _export(source, out, clock, runner="p1")
    assert not os.path.lexists(out)
    rows = source.query_audit()[before:]
    assert [(row.action, row.actor, row.item_id, row.time) for row in rows] == [
        ("refused_export", "p1", None, clock.now)
    ]

    _export(source, out, clock, runner="p0")
    assert read_manifest(out).kind == "operator"
    rows = source.query_audit()[before + 1 :]
    assert [(row.action, row.actor, row.item_id, row.time) for row in rows] == [
        ("export", "p0", None, clock.now)
    ]


def test_an_export_is_private_and_holds_no_secret(
    source: Store, tmp_path: Path, clock: FakeClock
) -> None:
    snapshot = source.snapshot()
    out = tmp_path / "out"
    report = _export(source, out, clock)
    assert report.path == str(out)
    assert report.items == len(snapshot.items)
    assert report.counts == {
        name: len(getattr(snapshot, name)) for name in type(snapshot).model_fields
    }
    assert report.records == sum(n for name, n in report.counts.items() if name != "items")

    entries = [out, *out.rglob("*")]
    assert all(stat.S_IMODE(entry.lstat().st_mode) == 0o700 for entry in entries if entry.is_dir())
    assert all(stat.S_IMODE(entry.lstat().st_mode) == 0o600 for entry in entries if entry.is_file())
    assert any(entry.is_file() for entry in entries)

    stored = b"".join(entry.read_bytes() for entry in sorted(entries) if entry.is_file())
    leaked = _secret(source).encode() in stored
    assert not leaked
    # Positive control: what the archive must hold is found in the same bytes.
    assert snapshot.tombstones[0].keyed_hash.encode() in stored
    assert json.dumps(_A).encode() in stored

    manifest = read_manifest(out)
    verified = hmac.compare_digest(manifest.check or "", manifest_mac(_secret(source), manifest))
    assert verified

    archived = snapshot_from(read_tree(out, manifest))
    assert archived.audit == snapshot.audit
    assert "export" not in {row.action for row in archived.audit}
    assert source.query_audit()[-1].action == "export"


def test_an_export_too_large_for_one_archive_writes_nothing(
    source: Store, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    largest = max(len(text.encode()) for text in tree_files(source.snapshot()).values())
    with monkeypatch.context() as patch:
        patch.setattr(layout, "MAX_FILE_BYTES", largest - 1)
        with pytest.raises(PortableError, match="^the store is too large for one archive$"):
            _export(source, out, clock)
    assert os.listdir(tmp_path) == []

    with monkeypatch.context() as patch:
        patch.setattr(layout, "MAX_MANIFEST_BYTES", 64)
        with pytest.raises(PortableError, match="^the store is too large for one archive$"):
            _export(source, out, clock)
    assert os.listdir(tmp_path) == []
    assert "export" not in {row.action for row in source.query_audit()}

    # Positive control: at the limits as they are, the same store exports.
    _export(source, out, clock)
    assert os.listdir(tmp_path) == ["out"]


def test_an_export_refuses_a_path_that_exists(
    source: Store, tmp_path: Path, clock: FakeClock
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(PortableError, match="^the path exists$"):
        _export(source, out, clock)
    assert os.listdir(out) == []


# --- restore -------------------------------------------------------------------------------


def test_export_then_restore_is_lossless(
    source: Store, target: Store, tmp_path: Path, clock: FakeClock
) -> None:
    snap = source.snapshot()
    out = tmp_path / "out"
    exported = _export(source, out, clock)
    clock.tick(days=1)

    report = restore_store(target, out, secret=_secret(source), actor="op")

    assert_restored(snap, target)
    assert target.query_audit()[-1].actor == "op"
    assert report.items == len(snap.items)
    assert report.counts == exported.counts
    assert report.records == exported.records
    stoned = sum(tombstoned(source, item) for item in snap.items)
    assert stoned >= 1
    assert report.stone_matches == stoned
    retracted = next(item for item in snap.items if item.core.claim == _R)
    restored = {item.core.id: item for item in target.snapshot().items}
    assert restored[retracted.core.id].status == Status.RETRACTED
    blocked = tombstoned(target, forgotten_claim())
    assert blocked


def test_restore_refuses_an_archive_that_does_not_verify(  # Review Focus 3
    source: Store, target: Store, tmp_path: Path, clock: FakeClock
) -> None:
    out = tmp_path / "out"
    _export(source, out, clock)
    before = target.snapshot()
    not_verified = "^the archive does not verify under this KB secret$"

    def refused(root: Path, secret: str, phrase: str) -> None:
        __tracebackhide__ = True
        with pytest.raises(PortableError, match=phrase) as caught:
            restore_store(target, root, secret=secret, actor="op")
        leaked = _secret(source) in str(caught.value)
        assert not leaked
        assert target.snapshot() == before

    refused(out, "cd" * 32, not_verified)
    refused(out, _secret(source)[:-1], "^the KB secret is not 64 hex digits$")

    counted = _copy(out, tmp_path, "counts")
    manifest = read_manifest(counted)
    counts = {**manifest.counts, "items": manifest.counts["items"] + 1}
    _write_manifest(counted, manifest.model_copy(update={"counts": counts}))
    refused(counted, _secret(source), not_verified)

    edited = _copy(out, tmp_path, "item")
    _edit_item(edited, _A, lambda front: front["core"]["topics"].append("edited"))
    _write_manifest(edited, _rehashed(edited))
    refused(edited, _secret(source), not_verified)

    unchecked = _copy(out, tmp_path, "unchecked")
    _write_manifest(unchecked, read_manifest(unchecked).model_copy(update={"check": None}))
    refused(unchecked, _secret(source), not_verified)

    # Positive control: the archive as written restores under the source's secret.
    restore_store(target, out, secret=_secret(source), actor="op")
    assert len(target.snapshot().items) == len(source.snapshot().items)


def test_restore_refuses_a_damaged_or_unsafe_archive(
    source: Store, target: Store, tmp_path: Path, clock: FakeClock
) -> None:
    out = tmp_path / "out"
    _export(source, out, clock)
    before = target.snapshot()
    schema_version = read_manifest(out).schema_version

    def scope_off_one_line(front: dict[str, Any]) -> None:
        front["core"]["scope"]["id"] += "\n"

    def topic_with_a_nul(front: dict[str, Any]) -> None:
        front["core"]["topics"].append("deploys\u0000")

    def schema_version_beyond_json(front: dict[str, Any]) -> None:
        front["core"]["schema_version"] = 2**60

    def person_holding_a_list(root: Path) -> None:
        person = next(path for path in read_manifest(root).files if "/persons/" in path)
        (root / person).write_text("[]")

    cases: list[tuple[str, Callable[[Path], None], dict[str, Any], str]] = [
        ("fallback", lambda root: None, {"kind": "fallback"}, "not an operator archive"),
        (
            "schema",
            lambda root: None,
            {"schema_version": schema_version + 1},
            "the archive is of another schema version",
        ),
        (
            "scope",
            lambda root: _edit_item(root, _A, scope_off_one_line),
            {},
            "the archive holds a scope that is not a scope",
        ),
        (
            "nul",
            lambda root: _edit_item(root, _A, topic_with_a_nul),
            {},
            "the archive holds text that cannot be stored",
        ),
        ("person", person_holding_a_list, {}, "the archive is damaged"),
        (
            "core",
            lambda root: _edit_item(root, _A, schema_version_beyond_json),
            {},
            "the archive is damaged",
        ),
    ]
    for name, damage, changes, phrase in cases:
        root = _copy(out, tmp_path, name)
        damage(root)
        _resealed(root, source, **changes)
        with pytest.raises(PortableError, match=f"^{phrase}$"):
            restore_store(target, root, secret=_secret(source), actor="op")
        assert target.snapshot() == before, name


def test_a_restore_into_a_store_that_holds_something_is_refused(
    source: Store, target: Store, tmp_path: Path, clock: FakeClock
) -> None:
    out = tmp_path / "out"
    _export(source, out, clock)
    target.put_person(ALICE_PERSON, actor="x")
    before = target.snapshot()
    with pytest.raises(StoreError, match="^restore takes a store that holds nothing yet$"):
        restore_store(target, out, secret=_secret(source), actor="op")
    assert target.snapshot() == before
