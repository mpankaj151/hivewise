"""The erasure report, and reading its messages again later (spec Erasure > Who may erase).

`forget` and `forget_person` erase and return a report that shows claim text, sources and
co-contributor names only for an item in a scope its runner reads, and ids and counts for
every other (Review Focus 4). A candidate or expired row is someone's private review queue,
so it is shown only to the person whose queue it sits in. Every message that carried an
erased item, or was addressed to the erased person, is listed by id and state; its ref only
to a reader of every scope its record names (rulings R3-1 and R4-1). Every text is one safe
line (Review Focus 5). The later read of the messages is for the eraser or an admin.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from hivewise_core import erasure, withdrawal
from hivewise_core.erasure import (
    erasure_status,
    forget_person_reported,
    forget_reported,
    message_lines,
)
from hivewise_core.errors import NotAuthorised, TransportError
from hivewise_core.ingest_context import (
    INGEST_READER,
    SLACK_ANSWER,
    audit,
    notice_for_item,
    notice_for_source,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.notifier import recall_due
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.records import MessageKind, MessageState, NoticeKind, OutboxMessage, Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    LinkType,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Store
from hivewise_core.testing.erasure import CAROL, context, kept
from hivewise_core.testing.factories import (
    ALICE,
    SOLO,
    T0,
    FakeClock,
    make_dispute,
    make_item,
    make_key,
    team_graph,
)
from hivewise_core.testing.scope_leaks import seed_team
from hivewise_core.testing.sources import graph_of, opted_in, source_config, speaker_persons
from hivewise_core.testing.transport import FakeTransport
from hivewise_core.wire import ERASURE_SURFACES, WithdrawalSummary
from hivewise_core.withdrawal import retract
from hivewise_sqlite.store import SqliteStore

THREAD = "C0PLATFORM:1700000000.000100"
DIRECT = "D0ALICE:1700000001.000200"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    made: Store
    if request.param == "memory":
        made = MemoryStore(FakeEmbedder(16), clock=clock)
    else:
        made = SqliteStore(":memory:", FakeEmbedder(16), clock=clock)
    for person in speaker_persons():
        made.put_person(person, actor="seed")
    yield made
    made.close()


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _source(link: str, excerpt: str = "said so") -> Source:
    return Source(type="session", link=link, excerpt=excerpt, captured_at=T0)


def _merge(store: Store, target: Item, author: Author, corroborator: str | None) -> Item:
    """A copy by `author` merged into `target`, with `corroborator`; the copy as made."""
    copy = make_item(claim=f"{author.display_name}'s copy of it.", author=author)
    store.merge(
        target.core.id,
        copy.core.id,
        [_source(f"https://example.test/{copy.core.id}")],
        corroborator,
        author=author,
        content_hash=copy.content_hash,
        actor="t",
    )
    return copy


def _cited(store: Store, item: Item, post: str, clock: FakeClock) -> None:
    """One audit row as `record_answer` writes it for a citation a kept reply showed."""
    audit(
        store,
        action=SLACK_ANSWER,
        item_id=item.core.id,
        actor="p1",
        related_id=post,
        now=clock.now,
    )


def _sent(
    store: Store,
    *,
    recipient: str,
    created: FakeClock,
    sent: bool = True,
    **fields: object,
) -> OutboxMessage:
    """A message to `recipient` created at `created.now`: SENT with ref "fake-1" when
    `sent`, else PENDING and never attempted; stored."""
    state: dict[str, object] = (
        {
            "state": MessageState.SENT,
            "attempts": 1,
            "sent_at": created.now,
            "transport_ref": "fake-1",
        }
        if sent
        else {}
    )
    message = OutboxMessage.build(
        id=new_item_id(),
        recipients=[recipient],
        created_at=created.now,
        not_before=created.now,
        **(state | fields),
    )
    store.put_message(message, actor="seed")
    return message


def _undeletable() -> FakeTransport:
    transport = FakeTransport()
    transport.undeletable = True
    return transport


def test_a_readable_forget_shows_the_claim_sources_and_names(
    store: Store, clock: FakeClock
) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    _merge(store, item, CAROL, "p3")
    _merge(store, item, ALICE, None)  # her own restatement: no co-contribution
    report = forget_reported(
        store,
        item.core.id,
        person_id="p1",
        everyone=False,
        reader=team_graph().reader("p1"),
        context=context(store, clock),
        actor="p1",
    )
    stones = [stone for stone in store.tombstones_since(T0 - timedelta(days=1))]
    assert report.command == "forget" and report.subject == item.core.id
    assert report.summary == WithdrawalSummary(
        item_id=item.core.id,
        merged=False,
        merged_into=None,
        tombstones=len(stones),
        unlinked=0,
        restored=[],
        rechecked=0,
        notified=1,
        deferred=0,
    )
    assert report.person is None
    [view] = report.items
    assert (view.item_id, view.how, view.shown) == (item.core.id, "forgotten", True)
    assert (view.claim, view.scope) == ("Alice's platform claim.", "team:platform")
    assert [source.link for source in view.sources] == ["session://1"]
    assert (view.co_contributors, view.co_contributor_count) == (["Carol"], 1)
    assert (report.not_owned, report.not_owned_hidden) == (["session://1"], 0)
    assert report.surfaces == ERASURE_SURFACES


def test_an_unreadable_item_is_an_id_and_counts(store: Store, clock: FakeClock) -> None:
    # Review Focus 4: dave wrote it in a team he is not in.
    seeded = seed_team(store, clock)
    daves = seeded.members["platform"][1]
    report = forget_person_reported(
        store,
        "p4",
        runner="p4",
        reader=team_graph().reader("p4"),
        context=context(store, clock),
        actor="p4",
    )
    [view] = [v for v in report.items if v.item_id == daves.core.id]
    assert (view.shown, view.how, view.scope, view.claim, view.sources, view.co_contributors) == (
        False,
        "erased",
        None,
        None,
        [],
        [],
    )
    dumped = report.model_dump_json()
    leaked = any(text in dumped for text in ("Thursday", "team:platform", "session://", "Alice"))
    assert not leaked
    assert report.not_owned == [] and report.not_owned_hidden == 1
    assert report.command == "forget_person" and report.summary is None


def test_an_admin_outside_every_scope_sees_ids_only(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = seed_team(store, clock)
    alices, daves = seeded.members["platform"]
    # Alice's erasure unlinks dave's live platform item, so it is re-checked.
    store.link(alices.core.id, LinkType.RELATED, daves.core.id, actor="t")
    results: list[erasure.PersonErasure] = []
    real = erasure.forget_person

    def spy(*args: object, **kwargs: object) -> erasure.PersonErasure:
        done = real(*args, **kwargs)  # type: ignore[arg-type]
        results.append(done)
        return done

    monkeypatch.setattr(erasure, "forget_person", spy)
    report = forget_person_reported(
        store,
        "p1",
        runner="p0",
        reader=team_graph().reader("p0"),
        context=context(store, clock),
        actor="p0",
    )
    [done] = results
    hers = [seeded.items["person:p1"], alices]
    texts = [
        *(item.core.claim for item in hers),
        *(str(item.core.scope) for item in hers),
        *(source.link for item in hers for source in item.core.sources),
    ]
    dumped = report.model_dump_json()
    leaked = any(text in dumped for text in texts)
    assert not leaked
    assert report.items and all(not view.shown for view in report.items)
    assert done.rechecked == [daves.core.id]  # the unfiltered result re-checked it
    assert report.person is not None and report.person.rechecked == 0  # root reads none
    assert [v.item_id for v in report.items] == sorted(v.item_id for v in report.items)


@pytest.mark.parametrize(("runner", "shown"), [("p3", True), ("p6", False)])
def test_a_queue_row_is_shown_only_to_its_own_person(
    store: Store, clock: FakeClock, runner: str, shown: bool
) -> None:
    fran = Person(person_id="p6", display_name="Fran", teams=["platform"], org="acme", admin=True)
    store.put_person(fran, actor="seed")
    candidate = kept(store, "Carol's candidate, waiting for her.", status=Status.CANDIDATE)
    report = forget_person_reported(
        store,
        "p3",
        runner=runner,
        reader=graph_of(store).reader(runner),
        context=context(store, clock),
        actor=runner,
    )
    [view] = [v for v in report.items if v.item_id == candidate.core.id]
    assert view.shown is shown
    if shown:
        assert (view.how, view.claim) == ("discarded", "Carol's candidate, waiting for her.")
    else:
        assert (view.how, view.claim) == ("erased", None)


@pytest.mark.parametrize(("delegate", "shown"), [(None, False), ("p3", True)])
def test_a_team_source_candidate_is_shown_only_to_its_reviewers(
    store: Store, clock: FakeClock, delegate: str | None, shown: bool
) -> None:
    config = source_config(delegate=delegate)  # owner p1
    opted_in(store, config)
    ctx = dataclasses.replace(context(store, clock), sources=[config])
    # Carol's ("authored"), yet in the source's reviewers' queue, never in its speaker's.
    spoken = Author(person_id="p3", display_name="Carol", harvester_id="source:standup")
    claim = "Carol said in standup that deploys move."
    candidate = kept(store, claim, author=spoken, status=Status.CANDIDATE)
    report = forget_person_reported(
        store,
        "p3",
        runner="p3",
        reader=graph_of(store).reader("p3"),
        context=ctx,
        actor="p3",
    )
    [view] = [v for v in report.items if v.item_id == candidate.core.id]
    leaked = claim in report.model_dump_json()
    assert view.shown is shown and leaked is shown
    if not shown:
        assert view.how == "erased"


def test_everyone_is_named_in_the_report(store: Store, clock: FakeClock) -> None:
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p3"])])
    item = kept(store, "Alice's deploys claim.", author=ALICE)
    report = forget_reported(
        store,
        item.core.id,
        person_id="p3",
        everyone=True,
        reader=team_graph().reader("p3"),
        context=context(store, clock, owners),
        actor="p3",
    )
    assert report.command == "forget_everyone"
    assert store.get(item.core.id, SOLO) is None


@pytest.mark.parametrize("left", [False, True])
def test_a_merged_id_reports_its_entry(store: Store, clock: FakeClock, left: bool) -> None:
    target = kept(store, "Alice's platform claim.", author=ALICE)
    carols = _merge(store, target, CAROL, "p3")
    if left:  # carol left the target's scope; she may still erase her own entry
        store.put_person(Person(person_id="p3", display_name="Carol", org="acme"), actor="seed")
    report = forget_reported(
        store,
        carols.core.id,
        person_id="p3",
        everyone=False,
        reader=graph_of(store).reader("p3"),
        context=context(store, clock),
        actor="p3",
    )
    [view] = report.items
    assert report.summary is not None and report.summary.merged
    if left:
        assert (view.how, view.shown, view.merged_into, view.scope) == (
            "erased",
            False,
            None,
            None,
        )
        assert view.sources == [] and report.summary.merged_into is None
    else:
        assert (view.how, view.shown, view.merged_into) == ("merged_entry", True, target.core.id)
        assert view.claim is None and view.scope == "team:platform"
        assert [s.link for s in view.sources] == [f"https://example.test/{carols.core.id}"]
        assert report.summary.merged_into == target.core.id
    assert view.item_id == carols.core.id


def test_messages_are_listed_by_state(store: Store, clock: FakeClock) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    store.put_notice(notice, actor="seed")
    noticed = dict(kind=MessageKind.NOTICE, notice_id=notice.id, item_id=item.core.id)
    sent = _sent(store, recipient="p1", created=clock, **noticed)
    clock.tick(minutes=1)
    pending = _sent(store, recipient="p1", created=clock, sent=False, **noticed)
    _cited(store, item, THREAD, clock)
    clock.tick(minutes=1)
    reader = team_graph().reader("p1")
    ctx = context(store, clock)
    report = forget_reported(
        store, item.core.id, person_id="p1", everyone=False, reader=reader, context=ctx, actor="p1"
    )
    assert [(m.kind, m.state, m.pending) for m in report.messages] == [
        (MessageKind.NOTICE, MessageState.RECALL, True),
        (MessageKind.NOTICE, MessageState.CANCELLED, False),
        (MessageKind.APP_REPLY, MessageState.RECALL, True),
    ]
    assert [m.id for m in report.messages][:2] == [sent.id, pending.id]
    assert all(m.ref is None for m in report.messages)

    # The notice's delete raises; the reply's answers that it cannot be deleted.
    failing = _undeletable()
    failing.delete_failures = [TransportError("slack:ratelimited")]
    recall_due(store, failing, now=clock.now, actor="worker")
    stored = store.get_message(sent.id)
    assert stored is not None and stored.error is not None
    lines = message_lines(store, reader=reader, item_ids=[item.core.id])
    assert [(m.state, m.pending, m.error) for m in lines] == [
        (MessageState.RECALL, True, stored.error),
        (MessageState.CANCELLED, False, None),
        (MessageState.UNDELETABLE, False, None),
    ]
    assert (lines[2].transport, lines[2].ref) == ("slack", f"slack:{THREAD}")
    assert lines[0].ref is None  # pending: nothing to delete by hand yet

    recall_due(store, _undeletable(), now=clock.now, actor="worker")
    notice_line = message_lines(store, reader=reader, item_ids=[item.core.id])[0]
    assert (notice_line.state, notice_line.transport, notice_line.ref) == (
        MessageState.UNDELETABLE,
        None,  # a bare ref names no transport
        "fake-1",
    )


@pytest.mark.parametrize(("runner", "shown"), [("p0", False), ("p1", True)])
def test_a_ref_is_shown_only_to_a_reader_of_every_scope_it_named(
    store: Store, clock: FakeClock, runner: str, shown: bool
) -> None:
    # Ruling R3-1.
    item = kept(store, "Alice's platform claim.", author=ALICE)
    _cited(store, item, THREAD, clock)
    ctx = context(store, clock)
    retract(store, item.core.id, person_id="p1", context=ctx, actor="p1")
    recall_due(store, _undeletable(), now=clock.now, actor="worker")
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.named_scopes) == (MessageState.UNDELETABLE, ["team:platform"])
    reader = team_graph().reader(runner)
    report = forget_reported(
        store,
        item.core.id,
        person_id=runner,
        everyone=False,
        reader=reader,
        context=ctx,
        actor=runner,
    )
    [line] = [m for m in report.messages if m.kind is MessageKind.APP_REPLY]
    assert (line.ref == f"slack:{THREAD}") is shown
    if not shown:
        assert line.ref is None
    later = erasure_status(
        store, item_ids=[item.core.id], person_id=runner, reader=reader, context=ctx, actor=runner
    )
    [again] = [m for m in later if m.kind is MessageKind.APP_REPLY]
    assert again == line
    leaked = "C0PLATFORM" in report.model_dump_json()
    assert leaked is shown


def test_a_reply_citing_an_unread_scope_shows_no_ref(store: Store, clock: FakeClock) -> None:
    # Ruling R3-1: carol reads team:platform, not person:p1.
    carols = kept(store, "Carol's platform claim.")
    alices = kept(store, "Alice's own note.", author=ALICE, scope=Scope.parse("person:p1"))
    _cited(store, carols, DIRECT, clock)
    _cited(store, alices, DIRECT, clock)
    ctx = context(store, clock)
    retract(store, carols.core.id, person_id="p3", context=ctx, actor="p3")
    recall_due(store, _undeletable(), now=clock.now, actor="worker")
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.named_scopes) == (
        MessageState.UNDELETABLE,
        ["person:p1", "team:platform"],
    )
    reader = team_graph().reader("p3")
    report = forget_reported(
        store,
        carols.core.id,
        person_id="p3",
        everyone=False,
        reader=reader,
        context=ctx,
        actor="p3",
    )
    [line] = [m for m in report.messages if m.kind is MessageKind.APP_REPLY]
    assert line.ref is None and line.state is MessageState.UNDELETABLE
    later = erasure_status(
        store, item_ids=[carols.core.id], person_id="p3", reader=reader, context=ctx, actor="p3"
    )
    assert [m.ref for m in later if m.kind is MessageKind.APP_REPLY] == [None]
    leaked = "D0ALICE" in report.model_dump_json()
    assert not leaked


@pytest.mark.parametrize(("runner", "shown"), [("p0", False), ("p1", True)])
def test_a_dispute_threads_ref_is_shown_only_to_a_reader_of_its_dispute(
    store: Store, clock: FakeClock, runner: str, shown: bool
) -> None:
    # Ruling R4-1: a ruled message names no item; its record is its dispute's scope.
    dispute = make_dispute(scope="team:platform")
    store.open_dispute(dispute, actor="seed")
    ruled = _sent(
        store,
        recipient="p3",
        created=clock,
        kind=MessageKind.DISPUTE_THREAD,
        dispute_id=dispute.id,
        event="ruled",
        transport_ref="fake-thread",
    )
    forget_person_reported(
        store,
        "p3",
        runner="p0",
        reader=team_graph().reader("p0"),
        context=context(store, clock),
        actor="p0",
    )
    recall_due(store, _undeletable(), now=clock.now, actor="worker")
    [line] = message_lines(store, reader=team_graph().reader(runner), recipient="p3")
    assert (line.id, line.state) == (ruled.id, MessageState.UNDELETABLE)
    assert (line.ref == "fake-thread") is shown
    if not shown:
        assert line.ref is None


@pytest.mark.parametrize("runner", ["p0", "p1", "p3"])
def test_an_empty_record_shows_its_ref_to_no_one(
    store: Store, clock: FakeClock, runner: str
) -> None:
    # Ruling R4-1: a co-contributor notice names no item, so its record is empty.
    notice = notice_for_source(
        _source("https://example.test/said"),
        kind=NoticeKind.CO_CONTRIBUTOR,
        recipient="p3",
        item_id=None,
        now=T0,
    )
    store.put_notice(notice, actor="seed")
    message = _sent(
        store, recipient="p3", created=clock, kind=MessageKind.NOTICE, notice_id=notice.id
    )
    forget_person_reported(
        store,
        "p3",
        runner="p0",
        reader=team_graph().reader("p0"),
        context=context(store, clock),
        actor="p0",
    )
    retired = store.get_message(message.id)
    assert retired is not None and retired.named_scopes == []
    recall_due(store, _undeletable(), now=clock.now, actor="worker")
    [line] = message_lines(store, reader=team_graph().reader(runner), recipient="p3")
    assert (line.id, line.state, line.ref) == (message.id, MessageState.UNDELETABLE, None)


def test_a_held_item_reapproved_before_the_batch_is_not_reported(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = make_key("p3")
    store.put_key(key, actor="seed")
    held = make_item(
        Status.HELD,
        claim="Alice's held claim, approved on Carol's device.",
        author=ALICE,
        approval=Approval(approver="p3", approved_at=T0),
    ).replace(signer_key_id=key.key_id)
    store.insert([held], actor="seed")
    ctx = context(store, clock)
    real = store.batch
    fired: list[bool] = []

    @contextmanager
    def batch() -> Iterator[None]:
        # Carol re-approves it after the plan was read and before the erasure's batch.
        if not fired:
            fired.append(True)
            withdrawal.reapprove(store, held.core.id, person_id="p3", context=ctx, actor="p3")
        with real():
            yield

    monkeypatch.setattr(store, "batch", batch)
    report = forget_person_reported(
        store, "p3", runner="p0", reader=team_graph().reader("p0"), context=ctx, actor="p0"
    )
    assert fired
    assert held.core.id not in [view.item_id for view in report.items]
    after = store.get(held.core.id, INGEST_READER)
    assert after is not None and after.status is Status.ACTIVE


def test_a_refused_forget_returns_nothing_and_changes_nothing(
    store: Store, clock: FakeClock
) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    with pytest.raises(NotAuthorised):
        forget_reported(
            store,
            item.core.id,
            person_id="p2",
            everyone=False,
            reader=team_graph().reader("p2"),
            context=context(store, clock),
            actor="p2",
        )
    last = store.query_audit()[-1]
    assert (last.action, last.item_id, last.actor) == ("refused_forget", item.core.id, "p2")
    assert _got(store, item.core.id) == item


def test_the_later_read_is_for_the_eraser_or_an_admin(store: Store, clock: FakeClock) -> None:
    item = kept(store, "Alice's platform claim.", author=ALICE)
    notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    store.put_notice(notice, actor="seed")
    message = _sent(
        store,
        recipient="p1",
        created=clock,
        kind=MessageKind.NOTICE,
        notice_id=notice.id,
        item_id=item.core.id,
    )
    ctx = context(store, clock)
    forget_reported(
        store,
        item.core.id,
        person_id="p1",
        everyone=False,
        reader=team_graph().reader("p1"),
        context=ctx,
        actor="p1",
    )

    def status(person_id: str, **target: object) -> list[str]:
        lines = erasure_status(
            store,
            person_id=person_id,
            reader=team_graph().reader(person_id),
            context=ctx,
            actor=person_id,
            **target,  # type: ignore[arg-type]
        )
        return [line.id for line in lines]

    assert status("p1", item_ids=[item.core.id]) == [message.id]
    assert status("p0", item_ids=[item.core.id]) == [message.id]
    audited = len(store.query_audit())
    with pytest.raises(NotAuthorised):  # carol reads it, but did not erase it
        status("p3", item_ids=[item.core.id])
    last = store.query_audit()[-1]
    assert (last.action, last.item_id, last.related_id, last.actor) == (
        "refused_erasure_status",
        None,
        None,
        "p3",
    )
    assert len(store.query_audit()) == audited + 1
    with pytest.raises(NotAuthorised):  # an id no one erased answers the same
        status("p3", item_ids=[new_item_id()])
    assert status("p0", recipient="p1") == [message.id]
    with pytest.raises(NotAuthorised):  # a person's messages are an admin's alone
        status("p1", recipient="p1")
    assert store.query_audit()[-1].action == "refused_erasure_status"


@pytest.mark.parametrize("runner", ["p0", "p3", "p4"])
def test_a_later_read_naming_nothing_is_a_callers_error(
    store: Store, clock: FakeClock, runner: str
) -> None:
    # No ids and no recipient would pass every runner's check vacuously.
    audited = len(store.query_audit())
    with pytest.raises(ValueError):
        erasure_status(
            store,
            person_id=runner,
            reader=team_graph().reader(runner),
            context=context(store, clock),
            actor=runner,
        )
    assert len(store.query_audit()) == audited  # refused before any check, unaudited


@pytest.mark.parametrize(("runner", "shown"), [("p0", False), ("p1", True)])
def test_an_unchained_ref_names_no_transport(
    store: Store, clock: FakeClock, runner: str, shown: bool
) -> None:
    # A ref no chain prefixed starts with a channel id, which is location metadata.
    item = kept(store, "Alice's platform claim.", author=ALICE)
    notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    store.put_notice(notice, actor="seed")
    message = _sent(
        store,
        recipient="p1",
        created=clock,
        kind=MessageKind.NOTICE,
        notice_id=notice.id,
        item_id=item.core.id,
        state=MessageState.UNDELETABLE,
        transport_ref="C0123:1700000000.000100",
        named_scopes=["team:platform"],
    )
    [line] = message_lines(store, reader=team_graph().reader(runner), item_ids=[item.core.id])
    assert (line.id, line.transport) == (message.id, None)
    leaked = "C0123" in line.model_dump_json()
    assert leaked is shown  # only in the ref, and only for a reader of its scope
    if not shown:
        assert line.ref is None


def test_transport_names_are_the_servers_transports() -> None:
    # Core cannot import the server, so its transports' names are read from their source.
    root = Path(__file__).resolve().parents[2] / "server" / "hivewise_server" / "transports"
    names = {
        match
        for module in ("slack.py", "email.py")
        for match in re.findall(r'^    name = "([a-z]+)"$', (root / module).read_text(), re.M)
    }
    assert names == set(erasure.TRANSPORT_NAMES)


def _strings(value: object) -> Iterator[str]:
    """Every string in a dumped model: each key and each value, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield from _strings(key)
            yield from _strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _strings(inner)


def test_report_text_is_one_safe_line(store: Store, clock: FakeClock) -> None:
    # Review Focus 5: nothing in the report can be read as another line of it.
    claim = "a\nforgot 01ARZ3NDEKTSV4RRFFQ69G5FAV: 9 tombstones\x1b[2J\u202e"
    link = "session://said\rforged: 0 tombstones"
    item = make_item(
        claim=claim, author=ALICE, sources=[_source(link, excerpt="said\nso\x1b[0m\u202e")]
    )
    store.insert([item], actor="seed")
    name = "Carol\nforgot 01ARZ3NDEKTSV4RRFFQ69G5FAV\u202e"
    _merge(store, item, Author(person_id="p3", display_name=name, harvester_id="h3"), "p3")
    report = forget_reported(
        store,
        item.core.id,
        person_id="p1",
        everyone=False,
        reader=team_graph().reader("p1"),
        context=context(store, clock),
        actor="p1",
    )
    [view] = report.items
    assert view.shown and view.claim == one_line_safe(claim)
    assert view.co_contributors == [one_line_safe(name)]
    assert report.not_owned == [one_line_safe(link)]
    texts = list(_strings(report.model_dump(mode="json")))
    unsafe = [
        text
        for text in texts
        if text != one_line_safe(text) or any(c in text for c in ("\n", "\r", "\x1b", "\u202e"))
    ]
    assert unsafe == []
