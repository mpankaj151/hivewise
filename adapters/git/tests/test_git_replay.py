"""The rebase's pure half (Task 10): `merge_files` merges whole files from a base and two
sides, and `violations` checks a merged state against the six rules of decision 26.

No git runs here. Each rule's test builds two sides that differ from one seed
(`seed_everything` on a `MemoryStore`, then one store call a side), merges them record by
record as `merge_files` merges their files, and shows the breach in both directions, with a
negative control that gives `[]`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import (
    AuditEvent,
    Dispute,
    MessageKind,
    NeedsReviewChunk,
    Notice,
    NoticeKind,
    OutboxMessage,
    Person,
    Principal,
    TombstoneKind,
    Vote,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    Author,
    Corroboration,
    Item,
    Link,
    LinkType,
    MergedSource,
    Scope,
    Source,
    Status,
    content_hash,
    new_item_id,
)
from hivewise_core.store import InsertOutcome, StoreSnapshot
from hivewise_core.testing.factories import ALICE, T0, FakeClock, make_item, make_key
from hivewise_core.testing.portability import seed_everything
from hivewise_git.replay import Conflict, merge_files, violations
from hivewise_git.repos import blob_id

EMBEDDER = FakeEmbedder(16)
CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
PLATFORM = Scope(kind="team", id="platform")
T_CLAIM = "Deploys are tagged on Monday."  # the seed's item A: votes, links, merges
F_CLAIM = "Staging is rebuilt nightly."  # the seed's item E: nothing names it but a dispute
Q_CLAIM = "Who owns the billing service?"


# --- merge_files ----------------------------------------------------------------------------


def _ids(files: dict[str, str]) -> dict[str, str]:
    return {path: blob_id(text.encode("utf-8")) for path, text in files.items()}


def test_merge_files_takes_each_sides_changes() -> None:
    base = {"a": "a0\n", "b": "b0\n", "c": "c0\n", "d": "d0\n"}
    ours = {"a": "a1\n", "b": "b0\n", "d": "d0\n", "e": "e1\n", "g": "g\n"}
    theirs = {"a": "a0\n", "b": "b2\n", "c": "c0\n", "f": "f2\n", "g": "g\n"}
    merged = merge_files(_ids(base), ours, theirs)
    assert merged.files == {"a": "a1\n", "b": "b2\n", "e": "e1\n", "f": "f2\n", "g": "g\n"}
    assert merged.ours == {"a", "c", "e", "g"}
    assert merged.theirs == {"b", "d", "f", "g"}


@pytest.mark.parametrize(
    "case", ["both_change", "change_and_delete", "delete_and_change", "both_add_differently"]
)
def test_merge_files_refuses_one_path_changed_twice(case: str) -> None:
    base = {"a": "a0\n"}
    ours, theirs = {
        "both_change": ({"a": "a1\n"}, {"a": "a2\n"}),
        "change_and_delete": ({"a": "a1\n"}, {}),
        "delete_and_change": ({}, {"a": "a2\n"}),
        "both_add_differently": ({"a": "a0\n", "n": "n1\n"}, {"a": "a0\n", "n": "n2\n"}),
    }[case]
    with pytest.raises(Conflict) as raised:
        merge_files(_ids(base), ours, theirs)
    assert raised.value.args == ()  # it carries nothing


def test_merge_files_never_merges_lines() -> None:  # decision 25
    lines = [f"line {n}\n" for n in range(1, 10)]
    ours = ["line one\n", *lines[1:]]
    theirs = [*lines[:-1], "line nine\n"]
    with pytest.raises(Conflict):
        merge_files(_ids({"a": "".join(lines)}), {"a": "".join(ours)}, {"a": "".join(theirs)})


# --- the two sides --------------------------------------------------------------------------


@dataclass
class _World:
    """A seeded memory store, its clock and its secret; `side()` copies it."""

    seed: MemoryStore
    clock: FakeClock
    extra: dict[str, Item]

    @property
    def secret(self) -> str:
        __tracebackhide__ = True
        return self.seed.get_meta().secret

    def side(self) -> MemoryStore:
        copy = MemoryStore(EMBEDDER, clock=self.clock)
        copy.load_state(
            self.seed.snapshot(), meta=self.seed.get_meta(), vectors=self.seed.vectors()
        )
        return copy

    def item(self, claim: str) -> Item:
        return next(item for item in self.seed.snapshot().items if item.core.claim == claim)


_KEYS: dict[str, Callable[[Any], object]] = {
    "items": lambda r: r.core.id,
    "votes": lambda r: (r.item_id, r.principal.id),
    "tombstones": lambda r: r.keyed_hash,
    "cursors": lambda r: (r.connector, r.scope),
    "persons": lambda r: r.person_id,
    "keys": lambda r: r.key_id,
    "tokens": lambda r: r.token_id,
    "disputes": lambda r: r.id,
    "notices": lambda r: r.id,
    "source_states": lambda r: r.name,
    "messages": lambda r: r.id,
    "needs_review": lambda r: r.id,
}


def _pick(seed: object, a: object, b: object) -> object:
    """One record merged as `merge_files` merges its file; AssertionError on a conflict."""
    if a == b:
        return a
    if a == seed:
        return b
    if b == seed:
        return a
    raise AssertionError("both sides changed one record")


def _merge(seed: StoreSnapshot, a: StoreSnapshot, b: StoreSnapshot) -> StoreSnapshot:
    """`a` and `b` merged record by record over `seed`, as `merge_files` merges their files."""
    fields: dict[str, Any] = {}
    for name, key in _KEYS.items():
        held = [{key(record): record for record in getattr(s, name)} for s in (seed, a, b)]
        picked = (
            _pick(*(h.get(k) for h in held)) for k in dict.fromkeys(k for h in held for k in h)
        )
        fields[name] = [record for record in picked if record is not None]
    for name in ("merged_order", "corroboration_order", "erased"):
        lists = [getattr(s, name) for s in (seed, a, b)]
        order = dict.fromkeys(x for listed in lists for x in listed)
        fields[name] = [x for x in order if _pick(*(x in listed or None for listed in lists))]
    fields["audit"] = [*seed.audit, *a.audit[len(seed.audit) :], *b.audit[len(seed.audit) :]]
    return StoreSnapshot(**fields)


def _check(world: _World, a: MemoryStore, b: MemoryStore) -> tuple[list[str], list[str]]:
    """`violations` in both directions over the merge of `a` and `b`."""
    sa, sb = a.snapshot(), b.snapshot()
    merged = _merge(world.seed.snapshot(), sa, sb)
    secret = world.secret
    return (
        list(violations(merged, sa, sb, secret=secret)),
        list(violations(merged, sb, sa, secret=secret)),
    )


@pytest.fixture
def world() -> _World:
    clock = FakeClock()
    seed = MemoryStore(EMBEDDER, clock=clock)
    seed_everything(seed, clock)
    candidate = make_item(Status.CANDIDATE, claim="Alerts page the on-call engineer.")
    seed.put_candidate(candidate)
    key = make_key("p1", public_key="Q" * 43)
    seed.put_key(key, actor="seed")
    signed = make_item(Status.CANDIDATE, claim="Hotfixes skip the release train.").replace(
        signature="c2lnbmVk", signer_key_id=key.key_id
    )
    seed.put_candidate(signed)
    clock.tick(minutes=1)
    return _World(seed, clock, {"candidate": candidate, "signed": signed})


def _sources(at: Any = T0) -> list[Source]:
    return [Source(type="session", link="session://9", excerpt="merged", captured_at=at)]


def _promote(store: MemoryStore, item_id: str, approver: str) -> None:
    """Approve the stored candidate as `approver`, then insert it: PROMOTED."""
    approved = store.approve(item_id, approver)
    (result,) = store.insert([approved.replace(status=Status.ACTIVE)], actor="ingest")
    assert result.outcome is InsertOutcome.PROMOTED


# --- erased_person --------------------------------------------------------------------------


def _naming_p3(world: _World, store: MemoryStore, kind: str) -> None:
    target = world.item(T_CLAIM)
    now = world.clock()
    if kind == "notice":
        notice = Notice(
            id=new_item_id(),
            recipient="p3",
            kind=NoticeKind.HELD,
            item_id=None,
            source_link=None,
            captured_at=None,
            created_at=now,
        )
        store.put_notice(notice, actor="p0")
    elif kind == "vote":
        principal = Principal(id="p3", person_id="p3", kind="human")
        store.record_vote(target.core.id, principal, "helpful", actor="p3")
    elif kind == "dispute":
        dispute = Dispute(
            id=new_item_id(),
            scope="team:platform",
            item_ids=[target.core.id],
            owner="p3",
            opened_at=now,
        )
        store.open_dispute(dispute, actor="p3")
    elif kind == "message":
        notice_id = store.snapshot().notices[0].id
        message = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p3"],
            notice_id=notice_id,
            created_at=now,
            not_before=now,
        )
        store.put_message(message, actor="p0")
    else:
        author, corroborator = (CAROL, None) if kind == "merged_entry" else (ALICE, "p3")
        hashed = content_hash("A claim the other side never saw.", PLATFORM)
        store.merge(
            target.core.id,
            new_item_id(),
            _sources(),
            corroborator,
            author=author,
            content_hash=hashed,
            actor="ingest",
        )


@pytest.mark.parametrize(
    "kind", ["notice", "vote", "dispute", "message", "merged_entry", "corroboration"]
)
def test_a_record_naming_a_person_the_other_side_erased_is_a_breach(
    world: _World, kind: str
) -> None:
    a, b = world.side(), world.side()
    assert b.delete_person("p3", actor="p0")
    _naming_p3(world, a, kind)
    forward, backward = _check(world, a, b)
    assert "erased_person" in forward
    assert "erased_person" in backward
    assert _check(world, a, world.side()) == ([], [])  # control: without B's erasure


# --- forgotten_item (ruling M5b2b-R4-1) -----------------------------------------------------


def _with_record(world: _World, snapshot: StoreSnapshot, kind: str, named: str) -> StoreSnapshot:
    """`snapshot` with one record of `kind` naming the item id `named`, added with
    model_copy."""
    target, question = world.item(T_CLAIM), world.item(Q_CLAIM)
    now = world.clock()
    update: dict[str, Any]

    def items(changed: Item) -> list[Item]:
        return [changed if i.core.id == changed.core.id else i for i in snapshot.items]

    if kind == "vote":
        principal = Principal(id="p4", person_id="p4", kind="human")
        vote = Vote(item_id=named, principal=principal, value="helpful", note=None, time=now)
        update = {"votes": [*snapshot.votes, vote]}
    elif kind in ("dispute", "dispute_ruling"):
        dispute = Dispute(
            id=new_item_id(),
            scope="team:platform",
            item_ids=[named] if kind == "dispute" else [target.core.id],
            owner="p1",
            opened_at=now,
            closed_at=None if kind == "dispute" else now,
            ruling_id=None if kind == "dispute" else named,
        )
        update = {"disputes": [*snapshot.disputes, dispute]}
    elif kind == "notice":
        notice = Notice(
            id=new_item_id(),
            recipient="p1",
            kind=NoticeKind.CONTESTED,
            item_id=named,
            source_link=None,
            captured_at=None,
            created_at=now,
        )
        update = {"notices": [*snapshot.notices, notice]}
    elif kind in ("message_item_id", "message_included"):
        message = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=world.seed.snapshot().notices[0].id,
            item_id=named if kind == "message_item_id" else None,
            included=[named] if kind == "message_included" else [],
            created_at=now,
            not_before=now,
        )
        update = {"messages": [*snapshot.messages, message]}
    elif kind == "merged_entry":
        held = next(i for i in snapshot.items if i.core.id == target.core.id)
        entry = MergedSource(
            entry_id="e" * 32,
            item_id=named,
            author=held.core.author,
            content_hash=content_hash("A fresh claim merged into T.", held.core.scope),
            signer_key_id=None,
            ingested_at=now,
            source=_sources()[0],
        )
        changed = held.replace(merged_sources=[*held.merged_sources, entry])
        update = {"items": items(changed), "merged_order": [*snapshot.merged_order, "e" * 32]}
    elif kind == "link":
        held = next(i for i in snapshot.items if i.core.id == target.core.id)
        changed = held.replace(links=[*held.links, Link(type=LinkType.RELATED, to_id=named)])
        update = {"items": items(changed)}
    else:
        held = next(i for i in snapshot.items if i.core.id == question.core.id)
        state = held.question_state
        assert state is not None
        answered = state.model_copy(update={"proposed_answers": [*state.proposed_answers, named]})
        update = {"items": items(held.replace(question_state=answered))}
    return snapshot.model_copy(update=update)


@pytest.mark.parametrize(
    "kind",
    [
        "vote",
        "dispute",
        "dispute_ruling",
        "notice",
        "message_item_id",
        "message_included",
        "merged_entry",
        "link",
        "proposed_answer",
    ],
)
def test_a_record_naming_an_item_the_other_side_forgot_is_a_breach(
    world: _World, kind: str
) -> None:
    f, t = world.item(F_CLAIM), world.item(T_CLAIM)
    seed = world.seed.snapshot()
    b = world.side()
    b.forget(f.core.id, actor="p1")
    forgotten = b.snapshot()
    stones = [s for s in forgotten.tombstones if s.item_id == f.core.id]
    assert stones  # control: B holds F's FORGET stones and the seed does not
    assert not any(s.item_id == f.core.id for s in seed.tombstones)

    def both(a: StoreSnapshot, b: StoreSnapshot, merged: StoreSnapshot) -> list[list[str]]:
        secret = world.secret
        return [
            list(violations(merged, a, b, secret=secret)),
            list(violations(merged, b, a, secret=secret)),
        ]

    a = _with_record(world, seed, kind, f.core.id)
    merged = _with_record(world, forgotten, kind, f.core.id)
    assert both(a, forgotten, merged) == [["forgotten_item"], ["forgotten_item"]]
    # Controls, each giving []: the same pair without B's forget;
    assert both(a, seed, a) == [[], []]
    # the same record naming T in place of F (a link from T to another item, since no item
    # links to itself);
    kept = world.item("Rollbacks need a ticket.") if kind == "link" else t
    a_t = _with_record(world, seed, kind, kept.core.id)
    assert both(a_t, forgotten, _with_record(world, forgotten, kind, kept.core.id)) == [[], []]
    # and the same record with F's stones in A's snapshot too (A holds every stone B holds).
    a_stoned = a.model_copy(update={"tombstones": [*a.tombstones, *stones]})
    assert both(a_stoned, forgotten, merged) == [[], []]


def test_what_the_general_rule_never_reads(world: _World) -> None:
    f = world.item(F_CLAIM)
    seed = world.seed.snapshot()
    b = world.side()
    b.forget(f.core.id, actor="p1")
    forgotten = b.snapshot()
    now = world.clock()
    row = AuditEvent(
        time=now, actor="p2", on_behalf_of=None, action="refused_forget", item_id=f.core.id
    )
    chunk = NeedsReviewChunk.build(
        id=new_item_id(),
        source="standup",
        scope="team:platform",
        link="meeting://standup/9",
        chunk_index=0,
        text='{"speaker": "S1", "text": "A chunk that names nothing."}',
        error="ValidationError",
        created_at=now,
    )
    for field, record in (("audit", row), ("needs_review", chunk)):
        a = seed.model_copy(update={field: [*getattr(seed, field), record]})
        merged = forgotten.model_copy(update={field: [*getattr(forgotten, field), record]})
        assert violations(merged, a, forgotten, secret=world.secret) == []
        assert violations(merged, forgotten, a, secret=world.secret) == []
    # control: the same A with a Dispute naming F
    a = _with_record(world, seed, "dispute", f.core.id)
    merged = _with_record(world, forgotten, "dispute", f.core.id)
    assert violations(merged, a, forgotten, secret=world.secret) == ["forgotten_item"]


# --- tombstone ------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["person", "name", None])
def test_an_item_the_other_sides_tombstone_blocks_is_a_breach(
    world: _World, key: str | None
) -> None:
    keys: dict[str | None, str | None] = dict(
        zip(["person", "name"], author_keys(ALICE), strict=True)
    )
    keys[None] = None
    author_key = keys[key]
    secret = world.secret
    # A FORGET stone of B against an item A inserts.
    a, b = world.side(), world.side()
    x = make_item(claim="A claim one side inserts and the other forgot.")
    a.insert([x], actor="ingest")
    b.put_tombstone(x.core.id, keyed_hash(secret, x.content_hash, author_key), TombstoneKind.FORGET)
    assert _check(world, a, b) == (["tombstone"], ["tombstone"])
    assert _check(world, a, world.side()) == ([], [])  # control: without B's stone
    # The same against a merged entry A adds to a seeded target.
    a, b = world.side(), world.side()
    hashed = content_hash("A claim merged on one side, forgotten on the other.", PLATFORM)
    a.merge(
        world.item(T_CLAIM).core.id,
        new_item_id(),
        _sources(),
        None,
        author=ALICE,
        content_hash=hashed,
        actor="ingest",
    )
    b.put_tombstone(new_item_id(), keyed_hash(secret, hashed, author_key), TombstoneKind.FORGET)
    assert _check(world, a, b) == (["tombstone"], ["tombstone"])
    assert _check(world, a, world.side()) == ([], [])
    # A candidate both sides hold, which A promotes while B writes its FORGET stone.
    candidate = world.extra["candidate"]
    a, b = world.side(), world.side()
    _promote(a, candidate.core.id, "p1")
    b.put_tombstone(
        candidate.core.id,
        keyed_hash(secret, candidate.content_hash, author_key),
        TombstoneKind.FORGET,
    )
    assert _check(world, a, b) == (["tombstone"], ["tombstone"])
    assert _check(world, a, world.side()) == ([], [])


def test_a_retraction_blocks_only_what_was_captured_before_it(world: _World) -> None:
    secret = world.secret
    (person_key, _) = author_keys(ALICE)
    stone_time = T0 + timedelta(days=30)
    world.clock.now = stone_time
    for captured, breach in ((T0, True), (stone_time + timedelta(hours=1), False)):
        # An item whose sources were all captured before the stone, and one captured after.
        x = make_item(claim="A retracted claim.", sources=_sources(captured))
        a, b = world.side(), world.side()
        a.insert([x], actor="ingest")
        b.put_tombstone(
            x.core.id,
            keyed_hash(secret, x.content_hash, person_key),
            TombstoneKind.RETRACTION,
        )
        assert any(s.time == stone_time for s in b.snapshot().tombstones)  # the store's clock
        expected = ["tombstone"] if breach else []
        assert _check(world, a, b) == (expected, expected)
        # A merged entry the same way.
        a, b = world.side(), world.side()
        hashed = content_hash("A retracted claim, merged.", PLATFORM)
        a.merge(
            world.item(T_CLAIM).core.id,
            new_item_id(),
            _sources(captured),
            None,
            author=ALICE,
            content_hash=hashed,
            actor="ingest",
        )
        b.put_tombstone(
            new_item_id(), keyed_hash(secret, hashed, person_key), TombstoneKind.RETRACTION
        )
        assert _check(world, a, b) == (expected, expected)


# --- revoked_key ----------------------------------------------------------------------------


def _key_of(world: _World) -> str:
    signer = world.extra["signed"].signer_key_id
    assert signer is not None
    return signer


def _revoked(world: _World, *, compromised: bool) -> MemoryStore:
    """B: the seed's key K revoked at T0 + 2h, compromised since T0 + 1h when `compromised`."""
    b = world.side()
    b.revoke_key(
        _key_of(world),
        revoked_at=T0 + timedelta(hours=2),
        compromised_since=T0 + timedelta(hours=1) if compromised else None,
        actor="p0",
    )
    return b


def _signed(world: _World, claim: str, status: Status = Status.ACTIVE) -> Item:
    return make_item(status, claim=claim).replace(
        signature="c2lnbmVk", signer_key_id=_key_of(world)
    )


@pytest.mark.parametrize(
    ("at", "compromised", "held", "breach"),
    [
        (T0 + timedelta(hours=1, minutes=1), True, False, True),  # after compromised_since
        (T0 + timedelta(minutes=59), True, False, False),  # before it and before revoked_at
        (T0 + timedelta(hours=2), False, False, True),  # at revoked_at, no compromise time
        (T0 + timedelta(hours=1, minutes=1), True, True, False),  # the same item already HELD
    ],
)
def test_an_item_signed_by_a_key_the_other_side_revoked_is_a_breach(
    world: _World, at: Any, compromised: bool, held: bool, breach: bool
) -> None:
    expected = ["revoked_key"] if breach else []
    b = _revoked(world, compromised=compromised)
    world.clock.now = at
    a = world.side()
    a.insert(
        [
            _signed(
                world, "Signed by a key revoked elsewhere.", Status.HELD if held else Status.ACTIVE
            )
        ],
        actor="ingest",
    )
    assert _check(world, a, b) == (expected, expected)
    assert _check(world, a, world.side()) == ([], [])  # control: without B's revocation


def test_an_entry_or_corroboration_signed_by_a_revoked_key_is_a_breach(world: _World) -> None:
    b = _revoked(world, compromised=True)
    target = world.item(T_CLAIM)
    # A merged entry signed by the key after the time.
    world.clock.now = T0 + timedelta(hours=1, minutes=1)
    a = world.side()
    a.merge(
        target.core.id,
        new_item_id(),
        _sources(),
        None,
        author=ALICE,
        content_hash=content_hash("Merged under a compromised key.", PLATFORM),
        signer_key_id=_key_of(world),
        actor="ingest",
    )
    assert _check(world, a, b) == (["revoked_key"], ["revoked_key"])
    assert _check(world, a, world.side()) == ([], [])
    # A corroboration signed by the key, recorded after the time (a breach) and before it.
    seed = world.seed.snapshot()
    for at, expected in ((T0 + timedelta(hours=1, minutes=1), ["revoked_key"]), (T0, [])):
        corroboration = Corroboration(
            entry_id="c" * 32, person_id="p1", signer_key_id=_key_of(world), ingested_at=at
        )

        def corroborated(
            snapshot: StoreSnapshot, entry: Corroboration = corroboration
        ) -> StoreSnapshot:
            held = next(i for i in snapshot.items if i.core.id == target.core.id)
            changed = held.replace(corroborated_by=[*held.corroborated_by, entry])
            items = [changed if i.core.id == target.core.id else i for i in snapshot.items]
            order = [*snapshot.corroboration_order, entry.entry_id]
            return snapshot.model_copy(update={"items": items, "corroboration_order": order})

        sa, sb = corroborated(seed), b.snapshot()
        merged = corroborated(sb)
        assert violations(merged, sa, sb, secret=world.secret) == expected
        assert violations(merged, sb, sa, secret=world.secret) == expected


def test_a_candidate_promoted_under_a_revoked_key_is_a_breach(world: _World) -> None:
    b = _revoked(world, compromised=True)
    world.clock.now = T0 + timedelta(hours=1, minutes=1)
    a = world.side()
    _promote(a, world.extra["signed"].core.id, "p1")
    assert _check(world, a, b) == (["revoked_key"], ["revoked_key"])
    assert _check(world, a, world.side()) == ([], [])


# --- approver -------------------------------------------------------------------------------


def test_an_item_approved_by_a_person_the_other_side_removed_from_its_scope_is_a_breach(
    world: _World,
) -> None:
    candidate = world.extra["candidate"]
    a, b = world.side(), world.side()
    b.put_person(Person(person_id="p3", display_name="Carol", org="acme"), actor="p0")
    _promote(a, candidate.core.id, "p3")
    assert _check(world, a, b) == (["approver"], ["approver"])
    assert _check(world, a, world.side()) == ([], [])  # control: Carol still in team:platform


def test_one_team_put_in_two_orgs_by_the_two_sides_is_an_approver_breach(
    world: _World,
) -> None:
    a, b = world.side(), world.side()
    for person in (
        Person(person_id="p1", display_name="Alice", teams=["platform"], org="beta"),
        Person(person_id="p3", display_name="Carol", teams=["platform"], org="beta"),
    ):
        a.put_person(person, actor="p0")
    b.put_person(
        Person(person_id="p2", display_name="Bob", teams=["finance", "platform"], org="acme"),
        actor="p0",
    )
    assert _check(world, a, b) == (["approver"], ["approver"])  # and it raises nothing
    assert _check(world, a, world.side()) == ([], [])  # control: without B's change


# --- duplicate_id ---------------------------------------------------------------------------


def test_an_id_that_is_a_row_on_one_side_and_a_merged_entry_on_the_other_is_a_breach(
    world: _World,
) -> None:
    x = make_item(claim="An item one side inserts and the other merges.")
    for merged_id, expected in ((x.core.id, ["duplicate_id"]), (new_item_id(), [])):
        a, b = world.side(), world.side()
        a.insert([x], actor="ingest")
        b.merge(
            world.item(T_CLAIM).core.id,
            merged_id,
            _sources(),
            None,
            author=ALICE,
            content_hash=content_hash("Merged on the other side.", PLATFORM),
            actor="ingest",
        )
        assert _check(world, a, b) == (expected, expected)


# --- two clean sides ------------------------------------------------------------------------


def test_two_clean_sides_break_nothing(world: _World) -> None:
    a, b = world.side(), world.side()
    targets = [i for i in world.seed.snapshot().items if i.status is Status.ACTIVE]
    for store, n, voted, target in ((a, 1, targets[0], targets[1]), (b, 2, targets[2], targets[3])):
        store.insert([make_item(claim=f"Side {n} inserted this.")], actor="ingest")
        store.record_vote(
            voted.core.id,
            Principal(id=f"v{n}", person_id="p4", kind="human"),
            "helpful",
            actor="p4",
        )
        store.merge(
            target.core.id,
            new_item_id(),
            _sources(),
            "p1",
            author=ALICE,
            content_hash=content_hash(f"Side {n} merged this.", PLATFORM),
            actor="ingest",
        )
    assert _check(world, a, b) == ([], [])
