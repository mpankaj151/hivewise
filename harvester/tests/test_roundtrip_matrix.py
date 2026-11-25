"""The round-trip matrix: an operator export of every adapter restored into every adapter,
lossless (spec Milestones > M5: "export then import is lossless between every pair of
adapters"), no archive of any adapter holds the KB secret, and an archive taken before an
erasure brings nothing of the erased back, by restore or by import. A time that passes
validation but cannot be converted to UTC is refused alike by every adapter, by import and by
restore.

The source is seeded with one of every record (`seed_everything`) and with the erasures M5's
plan requires the matrix to hold (`seed_erasures`). The target is compared with the source's
snapshot field by field, and then by behaviour: both answer the same reads alike.

The adapters are memory, SQLite, Postgres and git, so each pair test runs 16 ordered pairs. A
restore into git also survives the store's close and reopen, KB secret included, and the
archive of a snapshot restored into any adapter is the snapshot's own archive byte for byte,
but for the manifest and the one audit row the restore appends.
"""

from __future__ import annotations

import base64
import json
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

import hivewise_git.repos
from hivewise_core.erasure import forget_person
from hivewise_core.errors import ErasedPerson, PortableError, StoreError
from hivewise_core.ingest_context import INGEST_READER, tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Embedder, FakeEmbedder, OfflineCompleter, TokenBudget
from hivewise_core.portable.archive import export_store, restore_store
from hivewise_core.portable.claims import import_claims
from hivewise_core.portable.layout import (
    MANIFEST,
    Manifest,
    file_hashes,
    item_markdown,
    item_paths,
    manifest_mac,
    read_manifest,
    read_tree,
    record_json,
    scope_dir,
    snapshot_from,
    write_tree,
)
from hivewise_core.records import AuditEvent, Notice, NoticeKind, Principal
from hivewise_core.schema import (
    SCHEMA_VERSION,
    Item,
    Kind,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Reader, SearchQuery, Store
from hivewise_core.testing.erasure import context
from hivewise_core.testing.factories import (
    ALICE,
    TEAM_PERSONS,
    FakeClock,
    make_item,
    make_key,
    make_token,
)
from hivewise_core.testing.portability import (
    ErasedSeed,
    assert_restored,
    forgotten_claim,
    seed_erasures,
    seed_everything,
)
from hivewise_core.testing.sources import graph_of
from hivewise_core.withdrawal import forget_item
from hivewise_git.store import GitStore
from hivewise_git.testing import _no_sync
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema, require_dsn
from hivewise_sqlite.store import SqliteStore

ADAPTERS = ("memory", "sqlite", "postgres", "git")

# A token secret hash no other record holds, for the leak test's positive control.
_CONTROL_HASH = "c4" * 32

# A reader of every scope, who is no person of the seed.
_EVERY_SCOPE = Reader(person_id="x", scopes=None)

# Claims seed_everything writes: A, B, D, E, and R, which it retracts.
_A = "Deploys are tagged on Monday."
_B = "Rollbacks need a ticket."
_D = "Every org service uses one SSO provider."
_E = "Staging is rebuilt nightly."
_R = "The old VPN is still in use."


@contextmanager
def _git(root: Path, embedder: Embedder, clock: FakeClock) -> Iterator[GitStore]:
    """The git store at `root`, made when missing, closed afterwards. Each open makes its own
    `Git` (ruling T8-3). Its syncs are no-ops while it is open (ruling PF-3): the matrix
    checks what a store holds, and the git adapter's own tests pin the syncs."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hivewise_git.repos, "durable", _no_sync)
        store = GitStore(root, embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()


@contextmanager
def _opened(name: str, tmp_path: Path, embedder: Embedder, clock: FakeClock) -> Iterator[Store]:
    """An empty store of the adapter `name`, closed afterwards. A Postgres store lives in a
    fresh schema of its own, and skips the test cleanly without HIVEWISE_PG_DSN."""
    store: Store
    if name == "memory":
        store = MemoryStore(embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()
        return
    if name == "sqlite":
        store = SqliteStore(tmp_path / f"{uuid.uuid4().hex}.sqlite", embedder, clock=clock)
        try:
            yield store
        finally:
            store.close()
        return
    if name == "postgres":
        with fresh_schema(require_dsn()) as dsn:
            store = PgStore(dsn, embedder, clock=clock)
            try:
                yield store
            finally:
                store.close()
        return
    if name == "git":
        with _git(tmp_path / f"{uuid.uuid4().hex}.kb", embedder, clock) as store:
            yield store
        return
    raise AssertionError("no such adapter")


def _seeded(store: Store, clock: FakeClock) -> ErasedSeed:
    seed_everything(store, clock)
    return seed_erasures(store, clock)


def _secret(store: Store) -> str:
    """The store's KB secret."""
    __tracebackhide__ = True
    return store.get_meta().secret


def _export(store: Store, out: Path, clock: FakeClock) -> None:
    export_store(store, out, runner="p0", graph=graph_of(store), now=clock.now)


def _stoned(seed: ErasedSeed) -> list[Item]:
    """An item with each claim, scope and author a tombstone of the seed blocks: F, which
    seed_everything forgets, R, which it retracts, and each of seed_erasures' forgotten."""
    return [forgotten_claim(), make_item(claim=_R), *seed.forgotten]


def _servable(store: Store) -> list[Item]:
    """Every item search serves, by id: `make_item` gives every item the topic `deploys`."""
    hits = store.search(SearchQuery(text="deploys", k=50), _EVERY_SCOPE)
    return sorted((hit.item for hit in hits), key=lambda item: item.core.id)


def _nearest(store: Store, items: list[Item]) -> list[str | None]:
    """For each item, the id of the hit a vector-only search by the item's own claim ranks
    first by vector (not `hits[0]`, which trust may reorder); None when no hit has a vector
    rank of 1. It reads the vectors the store holds, which a restore embeds afresh."""
    embedder = FakeEmbedder(64)
    nearest: list[str | None] = []
    for item in items:
        vector = embedder.embed([item.core.claim])[0]
        hits = store.search(SearchQuery(vector=vector, k=50), _EVERY_SCOPE)
        nearest.append(next((hit.item.core.id for hit in hits if hit.vector_rank == 1), None))
    return nearest


def _behaviour(store: Store, seed: ErasedSeed, servable: list[Item]) -> object:
    """What the store answers to the reads the matrix compares across a restore; `servable`
    are the source's servable items, whose nearest vector hits are compared."""
    p1_key = make_key("p1").key_id
    returned = store.get(seed.returned_id, INGEST_READER)
    hits = store.search(SearchQuery(text="deploys", k=50), _EVERY_SCOPE)
    return (
        store.erased_person_ids(),
        store.list_tokens(seed.erased),
        [store.get(item_id, INGEST_READER) for item_id in seed.kept_ids],
        store.merged_entry(seed.merged_id),
        None if returned is None else returned.status,
        store.merged_entries_by_key(p1_key),
        store.list_questions(scopes=None, statuses=set(Status)),
        {hit.item.core.id for hit in hits},
        [tombstoned(store, item) for item in _stoned(seed)],
        store.is_erased(seed.recreated),
        store.get_person(seed.recreated),
        store.list_keys(seed.recreated),
        _nearest(store, servable),
    )


def _leaks(secret: str, stored: bytes, names: str) -> list[bool]:
    """Whether the archive's bytes, then its relative file names, hold the KB secret in any
    form: as stored (lowercase hex), uppercase hex, raw bytes, base64 and base64url (each
    unpadded, so a padded copy is found too). Each is a bare boolean."""
    __tracebackhide__ = True
    raw = bytes.fromhex(secret)
    forms = [
        secret.encode(),
        secret.upper().encode(),
        raw,
        base64.b64encode(raw).rstrip(b"="),
        base64.urlsafe_b64encode(raw).rstrip(b"="),
    ]
    named = names.encode()
    return [form in stored for form in forms] + [form in named for form in forms]


@pytest.mark.parametrize("source_name", ADAPTERS)
@pytest.mark.parametrize("target_name", ADAPTERS)
def test_export_then_import_is_lossless(source_name: str, target_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    with (
        _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as target,
    ):
        seed = _seeded(source, clock)
        snap = source.snapshot()
        _export(source, tmp_path / "a", clock)
        restore_store(target, tmp_path / "a", secret=_secret(source), actor="op")

        assert_restored(snap, target)
        servable = _servable(source)
        assert _behaviour(target, seed, servable) == _behaviour(source, seed, servable)
        # The probes find what the seed wrote, so the comparison above is not of empty reads.
        assert target.erased_person_ids() == sorted(["p9", seed.erased])
        assert [token.revoked_at is not None for token in target.list_tokens(seed.erased)] == [
            True,
            True,
        ]
        kept = {
            item.core.kind: item
            for item in (target.get(item_id, INGEST_READER) for item_id in seed.kept_ids)
            if item is not None
        }
        # The records Erin's erasure kept still name her: K's approval, QE's answer, the
        # dispute she owned and the source she is the delegate of.
        k, qe = kept[Kind.FACT], kept[Kind.OPEN_QUESTION]
        assert k.core.approval is not None and k.core.approval.approver == seed.erased
        assert qe.question_state is not None and qe.question_state.answered_by == seed.erased
        assert seed.erased in [dispute.owner for dispute in target.snapshot().disputes]
        retro = target.get_source_state("retro")
        assert retro is not None and retro.delegate == seed.erased
        assert target.merged_entry(seed.merged_id) is not None
        assert target.merged_entries_by_key(make_key("p1").key_id) != []
        assert servable != []
        # Each servable item is its own nearest vector hit, so the vector probe can fail.
        assert _nearest(target, servable) == [item.core.id for item in servable]
        returned = target.get(seed.returned_id, INGEST_READER)
        assert returned is not None and returned.status is Status.CANDIDATE
        assert all(tombstoned(target, item) for item in _stoned(seed))
        assert not target.is_erased(seed.recreated)
        assert target.get_person(seed.recreated) is not None
        assert [key.public_key for key in target.list_keys(seed.recreated)] == ["Q" * 43]

        # The erased-person guard holds on the target, and the re-created person is not erased.
        with pytest.raises(ErasedPerson):
            target.put_key(make_key(seed.erased, public_key="I" * 43), actor="op")
        target.put_key(make_key(seed.recreated, public_key="M" * 43), actor="op")


@pytest.mark.parametrize("source_name", ADAPTERS)
def test_an_archive_holds_no_secret_of_any_adapter(source_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    with _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source:
        _seeded(source, clock)
        source.put_token(make_token(secret_hash=_CONTROL_HASH), actor="seed")
        _export(source, tmp_path / "a", clock)
        root = tmp_path / "a"
        paths = sorted(root.rglob("*"))
        stored = b"".join(path.read_bytes() for path in paths if path.is_file())
        names = "\n".join(str(path.relative_to(root)) for path in paths)
        leaks = _leaks(_secret(source), stored, names)
    found = _CONTROL_HASH.encode() in stored
    assert found
    assert leaks == [False] * 10


@pytest.mark.parametrize("source_name", ADAPTERS)
def test_a_restore_into_git_survives_a_reopen(source_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    root = tmp_path / "restored.kb"
    with _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source:
        seed = _seeded(source, clock)
        before = source.snapshot()
        _export(source, tmp_path / "a", clock)
        with _git(root, FakeEmbedder(64), clock) as target:
            # Positive control: a new git store makes a KB secret of its own, so the check
            # after the reopen fails unless the restore's secret reached the disk.
            fresh = _secret(target) != _secret(source)
            assert fresh
            restore_store(target, tmp_path / "a", secret=_secret(source), actor="op")
            assert_restored(before, target)
        with _git(root, FakeEmbedder(64), clock) as reopened:
            assert_restored(before, reopened)
            same = _secret(reopened) == _secret(source)
            assert same
            servable = _servable(source)
            assert servable != []
            assert _behaviour(reopened, seed, servable) == _behaviour(source, seed, servable)


def _files(root: Path) -> dict[str, bytes]:
    """Every file under `root`, by its relative path."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("target_name", ADAPTERS)
def test_an_archive_is_the_same_from_every_adapter(target_name: str, tmp_path: Path) -> None:
    """The archive of a seeded memory store's snapshot restored into `target_name` is the
    memory store's own archive, taken with the same `now`: the same paths, and every file but
    manifest.json the same bytes, except that the audit files end with the one row `restore`
    appends (ruling PF-9; export writes no row into its own archive). Each adapter equal to
    the one archive makes all four equal."""
    clock = FakeClock()
    with (
        _opened("memory", tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as target,
    ):
        _seeded(source, clock)
        snap = source.snapshot()
        now = clock.now
        export_store(source, tmp_path / "source", runner="p0", graph=graph_of(source), now=now)
        target.restore(snap, actor="op", secret=_secret(source))
        export_store(target, tmp_path / "target", runner="p0", graph=graph_of(target), now=now)

    held, written = _files(tmp_path / "source"), _files(tmp_path / "target")
    assert sorted(written) == sorted(held)
    manifests = [read_manifest(tmp_path / name).files for name in ("source", "target")]
    assert sorted(manifests[1]) == sorted(manifests[0])
    audit = sorted(path for path in held if PurePosixPath(path).parent.name == "audit")
    assert len(audit) > 1  # records/ and scope directories both hold audit rows
    for path in sorted(held):
        if path != MANIFEST and path not in audit:
            assert written[path] == held[path], path
    tails: list[str] = []
    for path in audit:
        assert written[path].startswith(held[path]), path
        tails.extend(written[path][len(held[path]) :].decode().splitlines())

    # The rows restore is specified to append: one, read from the clock once, by the actor,
    # for no one and naming nothing, numbered after the snapshot's rows.
    restore = AuditEvent(
        time=now, actor="op", on_behalf_of=None, action="restore", item_id=None, related_id=None
    )
    expected = {"event": restore.model_dump(mode="json"), "n": len(snap.audit)}
    assert [json.loads(line) for line in tails] == [expected]
    root = tmp_path / "target"
    archived = snapshot_from(read_tree(root, read_manifest(root)))
    assert snap.audit != []
    assert archived.audit[: len(snap.audit)] == snap.audit
    assert archived.audit[len(snap.audit) :] == [restore]


def _claims(store: Store) -> list[str]:
    """The claim of every row the store holds, items and candidates, of any status."""
    return [item.core.claim for item in store.snapshot().items]


def _by_claim(store: Store, claim: str) -> Item:
    [item] = [item for item in store.snapshot().items if item.core.claim == claim]
    return item


def _with_carols_records(store: Store, clock: FakeClock) -> None:
    """Add a key, a vote and a notice of Carol's (p3) to a store seed_everything seeded, so
    an erasure of her has every kind of record to remove (controller ruling PF-5)."""
    a = _by_claim(store, _A)
    store.put_key(make_key("p3", public_key="g" * 43), actor="seed")
    store.record_vote(
        a.core.id, Principal(id="p3", person_id="p3", kind="human"), "helpful", actor="p3"
    )
    store.put_notice(
        Notice.build(
            id=new_item_id(),
            recipient="p3",
            kind=NoticeKind.CONTESTED,
            item_id=a.core.id,
            source_link="notice://carol",
            excerpt="notice excerpt carol",
            captured_at=clock.now,
            created_at=clock.now,
        ),
        actor="ingest",
    )
    clock.tick(minutes=1)


@pytest.mark.parametrize("source_name", ADAPTERS)
@pytest.mark.parametrize("target_name", ADAPTERS)
@pytest.mark.parametrize("erasure", ["forget", "forget_merged", "forget_person"])
def test_an_archive_taken_before_an_erasure_brings_nothing_back(
    source_name: str, target_name: str, erasure: str, tmp_path: Path
) -> None:
    clock = FakeClock()
    before = tmp_path / "before"
    with (
        _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as store,
    ):
        seed_everything(source, clock)
        _with_carols_records(source, clock)
        _export(source, before, clock)
        restore_store(store, before, secret=_secret(source), actor="op")

        # Positive control: the restored store holds Carol's records, so the probes of their
        # absence after her erasure can fail.
        assert store.list_keys("p3") != []
        assert store.votes_of([], person_id="p3") != []
        assert store.list_notices("p3", include_dismissed=True) != []
        assert store.merged_sources_of_person("p3") != []
        assert store.corroborations_of_person("p3") != []
        assert store.list_candidates("p3") != []

        # The erasure, on the restored store, through core.
        a, b = _by_claim(store, _A), _by_claim(store, _B)
        [(_, m1)] = [
            (target, entry)
            for target, entry in store.merged_sources_of_person("p2")
            if target == b.core.id
        ]
        ctx = context(store, clock)
        if erasure == "forget":
            forget_item(store, a.core.id, person_id="p1", everyone=False, context=ctx, actor="p1")
        elif erasure == "forget_merged":
            forget_item(store, m1.item_id, person_id="p2", everyone=False, context=ctx, actor="p2")
        else:
            forget_person(store, "p3", runner="p0", context=ctx, actor="p0")
        clock.tick(minutes=1)

        # Positive control: the archive holds what the erasure removed.
        stored = b"".join(path.read_bytes() for path in before.rglob("*") if path.is_file())
        needle = {"forget": _A, "forget_merged": m1.source.link, "forget_person": _D}[erasure]
        archived = needle.encode() in stored
        assert archived

        # (1) A restore refuses the store, which holds something, and writes nothing.
        unchanged = store.snapshot()
        with pytest.raises(StoreError):
            restore_store(store, before, secret=_secret(source), actor="op")
        assert store.snapshot() == unchanged

        # (2) An import reads the archive's live claims and queues none of the erased.
        scope = Scope.parse("person:p1" if erasure == "forget_merged" else "team:platform")
        report = import_claims(
            store,
            before,
            scope=scope,
            author=ALICE,
            reader=graph_of(store).reader("p1"),
            screen_completer=OfflineCompleter(),
            screen_budget=TokenBudget("screen", None),
            blocklist=[],
            now=clock.now,
        )
        claims = _claims(store)
        if erasure == "forget":
            holds_a = _A in claims
            assert not holds_a
            # Exactly A is blocked: B and E, live in team:platform, are present, and D, live
            # in org:acme, is queued, so a block of the unrelated claims would fail here.
            assert (report.blocked, report.present, report.refused) == (1, 2, 0)
            assert [_by_claim(store, claim).status for claim in (_B, _E)] == [Status.ACTIVE] * 2
            queued_claims = [item.core.claim for item in store.list_candidates("p1")]
            assert [claim for claim in queued_claims if claim in (_B, _D, _E)] == [_D]
            assert len(report.queued) == 1
        elif erasure == "forget_merged":
            assert store.merged_entry(m1.item_id) is None
            queued_b = [
                item
                for item in store.list_candidates("p1")
                if item.core.id in report.queued and item.core.claim == _B
            ]
            assert [len(item.core.sources) for item in queued_b] == [1]
            assert queued_b[0].core.sources[0].link == b.core.sources[0].link
            holds_m1_link = any(
                source.link == m1.source.link
                for item in store.snapshot().items
                if item.status is Status.CANDIDATE
                for source in item.core.sources
            )
            assert not holds_m1_link
        else:
            holds_d = _D in claims
            assert report.blocked >= 1
            assert not holds_d
            assert store.merged_sources_of_person("p3") == []
            assert store.corroborations_of_person("p3") == []
            assert store.get_person("p3") is None
            assert store.list_keys("p3") == []
            assert store.votes_of([], person_id="p3") == []
            assert store.list_notices("p3", include_dismissed=True) == []
            assert store.list_candidates("p3") == []

        # Every candidate the import queued is an unapproved candidate of the importer. Under
        # "forget_person" none is: A, B and E are live in team:platform and D is blocked.
        assert (report.queued == []) is (erasure == "forget_person")
        for item_id in report.queued:
            queued = store.get(item_id, INGEST_READER)
            assert queued is not None
            assert queued.status is Status.CANDIDATE
            assert queued.core.approval is None
            assert queued.core.author.person_id == "p1"


# --- times that overflow UTC (final review I-1) -------------------------------------------------

# Aware times that pass validation, yet overflow Python's range on conversion to UTC: SQLite
# cannot store them and Postgres stores a value it cannot read back.
_OVERFLOWING = ("0001-01-01T00:00:00+14:00", "9999-12-31T23:00:00-14:00")
# The first and last UTC times Python holds: every adapter stores and reads them back, and an
# extracted valid_from or an epoch-ms source time may be either, so both pass.
_EDGES = ("0001-01-01T00:00:00Z", "9999-12-31T00:00:00Z")


def _front(text: str, edit: Callable[[dict[str, Any]], None]) -> str:
    """An item file's text with its front matter rewritten through `edit`."""
    lines = text.split("\n")
    front = json.loads("\n".join(lines[1:-5]))
    edit(front)
    lines[1:-5] = [json.dumps(front, ensure_ascii=True, sort_keys=True, indent=2)]
    return "\n".join(lines)


def _dated(value: str) -> Callable[[dict[str, Any]], None]:
    def edit(front: dict[str, Any]) -> None:
        front["core"]["valid_from"] = value
        front["core"]["sources"][0]["captured_at"] = value

    return edit


@pytest.mark.parametrize("store_name", ADAPTERS)
def test_an_import_refuses_a_time_that_overflows_utc(store_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    good = make_item(claim="Releases ship weekly.")
    bad = [make_item(claim=f"Overflowing claim number {n}.") for n in range(len(_OVERFLOWING))]
    edges = [make_item(claim=f"Edge claim number {n}.") for n in range(len(_EDGES))]
    base = f"scopes/{scope_dir('team:platform')}/items"
    files = {f"{base}/{good.core.id}.md": item_markdown(good)}
    for item, value in [*zip(bad, _OVERFLOWING, strict=True), *zip(edges, _EDGES, strict=True)]:
        files[f"{base}/{item.core.id}.md"] = _front(item_markdown(item), _dated(value))
    manifest = Manifest(
        format="hivewise-export",
        layout=1,
        kind="fallback",
        created_at=clock.now,
        schema_version=SCHEMA_VERSION,
        counts={"items": len(files)},
        files=file_hashes(files),
    )
    write_tree(tmp_path / "a", files, manifest)
    with _opened(store_name, tmp_path, FakeEmbedder(64), clock) as store:
        report = import_claims(
            store,
            tmp_path / "a",
            scope=Scope.parse("team:platform"),
            author=ALICE,
            reader=_EVERY_SCOPE,
            screen_completer=OfflineCompleter(),
            screen_budget=TokenBudget("screen", None),
            blocklist=[],
            now=clock.now,
        )
        assert (len(report.queued), report.refused) == (1 + len(_EDGES), len(_OVERFLOWING))
        # The queue still reads on every adapter, and holds the good and the edge claims, an
        # edge one keeping its year-1 source time (valid_from 9999 is clamped to now).
        queued = {item.core.claim: item.core for item in store.list_candidates("p1")}
        assert set(queued) == {good.core.claim, *(item.core.claim for item in edges)}
        first = queued[edges[0].core.claim].sources[0].captured_at
        assert first.astimezone(UTC).year == 1


@pytest.mark.parametrize("source_name", ADAPTERS)
@pytest.mark.parametrize("target_name", ADAPTERS)
def test_the_edge_utc_times_round_trip_losslessly(
    source_name: str, target_name: str, tmp_path: Path
) -> None:
    clock = FakeClock()
    with (
        _opened(source_name, tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as target,
    ):
        for person in TEAM_PERSONS:  # p0, the admin who exports
            source.put_person(person, actor="seed")
        for n, text in enumerate(_EDGES):
            moment = datetime.fromisoformat(text)
            item = make_item(
                Status.CANDIDATE,
                claim=f"Edge claim number {n}.",
                valid_from=moment,
                sources=[Source(type="session", link="s://e", excerpt="e", captured_at=moment)],
            )
            source.put_candidate(item)
        snap = source.snapshot()
        assert sorted(item.core.valid_from.year for item in snap.items) == [1, 9999]
        _export(source, tmp_path / "a", clock)
        restore_store(target, tmp_path / "a", secret=_secret(source), actor="op")
        assert_restored(snap, target)


def _resealed(root: Path, secret: str) -> None:
    """Rewrite the archive's manifest with every file's hash recomputed from disk, MACed again
    under `secret`, so only the fault a test plants refuses it."""
    __tracebackhide__ = True
    manifest = read_manifest(root)
    files = {path: (root / path).read_text() for path in manifest.files}
    unsealed = manifest.model_copy(update={"files": file_hashes(files), "check": None})
    sealed = unsealed.model_copy(update={"check": manifest_mac(secret, unsealed)})
    (root / MANIFEST).write_text(record_json(sealed))


def _date_item(root: Path) -> None:
    """Date the item holding claim A in the year 1, at +14:00."""
    for path in item_paths(read_manifest(root).files):
        text = (root / path).read_text()
        if json.loads(text.split("\n")[-3]) == _A:
            (root / path).write_text(_front(text, _dated(_OVERFLOWING[0])))
            return
    raise AssertionError("no item file holds claim A")


def _date_tombstone(root: Path) -> None:
    """Date one tombstone, a record that is not an item, in the year 9999, at -14:00."""
    path = next(path for path in read_manifest(root).files if "/tombstones/" in path)
    stone = json.loads((root / path).read_text())
    stone["time"] = _OVERFLOWING[1]
    (root / path).write_text(json.dumps(stone))


@pytest.mark.parametrize("target_name", ADAPTERS)
def test_a_restore_refuses_a_time_that_overflows_utc(target_name: str, tmp_path: Path) -> None:
    clock = FakeClock()
    with (
        _opened("memory", tmp_path, FakeEmbedder(64), clock) as source,
        _opened(target_name, tmp_path, FakeEmbedder(64), clock) as target,
    ):
        seed_everything(source, clock)
        out = tmp_path / "out"
        _export(source, out, clock)
        before = target.snapshot()
        for name, damage in (("item", _date_item), ("record", _date_tombstone)):
            root = tmp_path / name
            shutil.copytree(out, root)
            damage(root)
            _resealed(root, _secret(source))
            with pytest.raises(PortableError, match="^the archive is damaged$"):
                restore_store(target, root, secret=_secret(source), actor="op")
            assert target.snapshot() == before, name
        # The positive control: the archive as exported restores.
        restore_store(target, out, secret=_secret(source), actor="op")
        assert len(target.snapshot().items) == len(source.snapshot().items)
