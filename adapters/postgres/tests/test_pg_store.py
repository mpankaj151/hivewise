import threading
import time
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import tombstoned
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import Tombstone, TombstoneKind
from hivewise_core.schema import LIVE_STATUSES, new_item_id
from hivewise_core.store import SearchQuery, Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import SOLO, FakeClock, make_dispute, make_item
from hivewise_core.testing.portability import (
    forgotten_claim,
    keyed_under_secret_of,
    restore_under_secret_of,
    same_secret,
    seed_everything,
)
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import require_dsn


class TestPgStore(StoreContract):
    @pytest.fixture
    def store(
        self, embedder: FakeEmbedder, clock: FakeClock, pg_schema_dsn: str
    ) -> Iterator[Store]:
        store = PgStore(pg_schema_dsn, embedder, clock=clock)
        yield store
        store.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def test_reopen_sees_the_same_items(pg_schema_dsn: str) -> None:
    first = PgStore(pg_schema_dsn, FakeEmbedder(16))
    item = make_item()
    try:
        first.insert([item], actor="ingest")
        meta = first.get_meta()
    finally:
        first.close()
    second = PgStore(pg_schema_dsn, FakeEmbedder(16))
    try:
        stored = second.get(item.core.id, SOLO)
        assert stored is not None and stored.core == item.core
        hits = second.search(SearchQuery(text=item.core.claim), SOLO)
        assert [h.item.core.id for h in hits] == [item.core.id]
        assert second.get_meta() == meta
    finally:
        second.close()


def test_a_driver_error_names_only_its_type_and_rolls_back(pg_schema_dsn: str) -> None:
    store = PgStore(pg_schema_dsn, FakeEmbedder(16))
    try:
        kept = make_item()
        store.insert([kept], actor="ingest")
        # A query vector of the wrong dimension fails inside the server, under a reader's
        # scope setting: the message names the driver's exception type and nothing else.
        wrong = SearchQuery(vector=[0.5] * 7)
        with pytest.raises(StoreError, match=r"^postgres: DataException$") as refused:
            store.search(wrong, SOLO)
        assert refused.value.__cause__ is None and refused.value.__suppress_context__
        dropped = make_item(claim="Backups run nightly.")
        with pytest.raises(StoreError, match=r"^postgres: DataException$"), store.batch():
            store.insert([dropped], actor="ingest")
            store.search(wrong, SOLO)
        # The batch rolled back whole, and the connection is usable again.
        assert store.get(dropped.core.id, SOLO) is None
        assert store.query_audit(item_id=dropped.core.id) == []
        assert [h.item.core.id for h in store.search(SearchQuery(text=kept.core.claim), SOLO)] == [
            kept.core.id
        ]
    finally:
        store.close()


def _waits_now(watcher: psycopg.Connection[dict[str, Any]], pid: int) -> bool:
    """Whether the backend `pid` waits for an advisory lock now."""
    row = watcher.execute(
        "SELECT count(*) AS waiting FROM pg_locks "
        "WHERE locktype = 'advisory' AND pid = %s AND NOT granted",
        (pid,),
    ).fetchone()
    return row is not None and bool(row["waiting"])


def _waits_on_the_writer_lock(watcher: psycopg.Connection[dict[str, Any]], pid: int) -> bool:
    """Whether the backend `pid` comes to wait for an advisory lock within ten seconds."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _waits_now(watcher, pid):
            return True
        time.sleep(0.05)
    return False


def test_two_connections_closing_one_dispute_commit_exactly_once(
    pg_schema_dsn: str, clock: FakeClock
) -> None:
    a = PgStore(pg_schema_dsn, FakeEmbedder(16), clock=clock)
    b = PgStore(pg_schema_dsn, FakeEmbedder(16), clock=clock)
    watcher = psycopg.connect(pg_schema_dsn, autocommit=True, row_factory=dict_row)
    try:
        dispute = make_dispute()
        a.open_dispute(dispute, actor="ingest")
        ruling_a, ruling_b = new_item_id(), new_item_id()
        raised: list[BaseException] = []

        def close_from_b() -> None:
            try:
                b.close_dispute(dispute.id, closed_at=clock.now, ruling_id=ruling_b, actor="p2")
            except BaseException as exc:
                raised.append(exc)

        thread = threading.Thread(target=close_from_b, daemon=True)
        with a.batch():
            a.close_dispute(dispute.id, closed_at=clock.now, ruling_id=ruling_a, actor="p1")
            thread.start()
            # B blocks on the writer lock A's batch holds, before it reads the dispute.
            assert _waits_on_the_writer_lock(watcher, b._conn.info.backend_pid)
        thread.join(10)
        assert not thread.is_alive()
        # B read the dispute only once A had committed, found it closed and wrote nothing.
        assert len(raised) == 1 and isinstance(raised[0], StoreError)
        assert str(raised[0]) == f"dispute {dispute.id} is already closed"
        stored = a.get_dispute(dispute.id)
        assert stored is not None and stored.ruling_id == ruling_a
        closes = [e for e in a.query_audit() if e.action == "close_dispute"]
        assert [e.actor for e in closes] == ["p1"]
    finally:
        watcher.close()
        a.close()
        b.close()


_SESSION = (
    "SELECT current_user AS who, current_setting('search_path') AS path, "
    "current_setting('TimeZone') AS zone"
)


def test_a_lost_connection_fails_its_call_and_the_next_call_reopens_it(
    pg_schema_dsn: str, clock: FakeClock
) -> None:
    store = PgStore(pg_schema_dsn, FakeEmbedder(16), clock=clock)
    admin = psycopg.connect(pg_schema_dsn, autocommit=True, row_factory=dict_row)
    try:
        kept = make_item()
        store.insert([kept], actor="ingest")
        opened = store._conn.execute(_SESSION).fetchone()
        assert opened is not None and (opened["who"], opened["zone"]) == ("hivewise_app", "UTC")
        assert opened["path"].startswith("hw_")  # the test schema, pinned before SET ROLE
        for lost_by in ("terminated", "terminated again"):
            # The server ends the store's backend, as a restart, a failover or an idle TCP
            # connection a load balancer drops would.
            pid = store._conn.info.backend_pid
            ended = admin.execute(
                "SELECT pg_terminate_backend(%s, 5000) AS ended", (pid,)
            ).fetchone()
            # False when the backend has not exited within the 5 seconds.
            assert ended is not None and ended["ended"] is True, lost_by
            # The call that meets the lost connection answers its StoreError, naming only a
            # type, and a write is never retried: nothing of it was written.
            lost = make_item(claim=f"Backups run nightly, {lost_by}.")
            with pytest.raises(StoreError, match=r"^postgres: \w+$") as refused:
                store.insert([lost], actor="ingest")
            assert refused.value.__cause__ is None, lost_by
            # The next call reopens the connection, in the session settings the store first
            # opened with, and runs: the role, the pinned search path and UTC, and the vector
            # type registered (a search embeds its query).
            stored = store.get(kept.core.id, SOLO)
            assert stored is not None and stored.core == kept.core, lost_by
            assert store.get(lost.core.id, SOLO) is None, lost_by
            assert store._conn.info.backend_pid != pid, lost_by
            assert store._conn.execute(_SESSION).fetchone() == opened, lost_by
            hits = store.search(SearchQuery(text=kept.core.claim), SOLO)
            assert [h.item.core.id for h in hits] == [kept.core.id], lost_by
        # A store closed by its owner stays closed: only a broken connection is reopened.
        store.close()
        with pytest.raises(StoreError, match=r"^postgres: \w+$"):
            store.get(kept.core.id, SOLO)
    finally:
        admin.close()
        store.close()


def test_a_forget_on_another_connection_lands_wholly_after_the_snapshot(
    pg_schema_dsn: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = PgStore(pg_schema_dsn, FakeEmbedder(16), clock=clock)
    b = PgStore(pg_schema_dsn, FakeEmbedder(16), clock=clock)
    watcher = psycopg.connect(pg_schema_dsn, autocommit=True, row_factory=dict_row)
    try:
        seed_everything(a, clock)
        [a_id] = [
            item.core.id
            for item in a.list_items(SOLO, statuses=LIVE_STATUSES)
            if item.core.claim == "Deploys are tagged on Monday."
        ]
        raised: list[BaseException] = []

        def forget_from_b() -> None:
            try:
                b.forget(a_id, actor="p1")
            except BaseException as exc:
                raised.append(exc)

        thread = threading.Thread(target=forget_from_b, daemon=True)
        original = a._snapshot_tombstones
        waited: list[bool] = []

        def hooked() -> list[Tombstone]:
            # Between the snapshot's item read and its tombstone read, B forgets A: B waits on
            # the writer lock the snapshot holds, or, were none held, commits before the read.
            thread.start()
            deadline = time.monotonic() + 10
            pid = b._conn.info.backend_pid
            while thread.is_alive() and time.monotonic() < deadline:
                if _waits_now(watcher, pid):
                    waited.append(True)
                    break
                time.sleep(0.05)
            return original()

        monkeypatch.setattr(a, "_snapshot_tombstones", hooked)
        snap = a.snapshot()
        # B came to wait on the writer lock the snapshot held, before it read anything.
        assert waited == [True]
        thread.join(10)
        assert not thread.is_alive() and raised == []

        # Wholly before: the snapshot holds A, and none of the stones its forget wrote.
        forget_stones = [
            s for s in snap.tombstones if s.item_id == a_id and s.kind is TombstoneKind.FORGET
        ]
        assert a_id in {item.core.id for item in snap.items}
        assert forget_stones == []

        # Afterwards: the forget landed whole.
        monkeypatch.undo()
        after = a.snapshot()
        assert a_id not in {item.core.id for item in after.items}
        assert [s for s in after.tombstones if s.item_id == a_id] != []
        assert {s.kind for s in after.tombstones if s.item_id == a_id} == {TombstoneKind.FORGET}
    finally:
        watcher.close()
        a.close()
        b.close()


def test_a_store_opened_before_a_restore_keys_by_the_restored_secret(
    pg_schema_dsn: str, clock: FakeClock
) -> None:
    embedder = FakeEmbedder(16)
    # A kb server, worker or serve that opened the schema before the restore.
    early = PgStore(pg_schema_dsn, embedder, clock=clock)
    target = PgStore(pg_schema_dsn, embedder, clock=clock)
    try:
        source = MemoryStore(embedder, clock=clock)
        seed_everything(source, clock)
        snap = source.snapshot()
        restore_under_secret_of(target, snap, source)

        blocked = tombstoned(early, forgotten_claim())
        assert blocked
        [a] = [item for item in snap.items if item.core.claim == "Deploys are tagged on Monday."]
        early.forget(a.core.id, actor="p1")
        found = target.has_tombstone(keyed_under_secret_of(source, a, "person:p1")) is not None
        assert found
        same = same_secret(early, source)
        assert same
    finally:
        early.close()
        target.close()


def test_every_postgres_test_skips_cleanly_without_a_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIVEWISE_PG_DSN", raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_dsn()
    assert skipped.value.msg == "HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md"
    # An empty value counts as unset.
    monkeypatch.setenv("HIVEWISE_PG_DSN", "")
    with pytest.raises(pytest.skip.Exception):
        require_dsn()


def test_the_postgres_outbox_is_filtered_by_the_query() -> None:
    import hivewise_postgres.store

    # The query is list_messages' only filter: no message is parsed to be filtered in Python.
    assert not hasattr(hivewise_postgres.store, "message_matches")
