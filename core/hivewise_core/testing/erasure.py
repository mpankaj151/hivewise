"""Test helpers every erasure test module shares (spec Erasure > `kb forget --person <id>`).

Carol (`CAROL`, p3, the person `speaker_persons()` gives the speaker name "Carol C.") is the
one erased. `SPOKEN` is an unlinked speaker recorded under that speaker name by a team
source, so an item of theirs is Carol's too (decision 2). `kept` stores an item as kept,
`blocked` asks whether a tombstone now blocks a claim for an author, and `context` is the
server-side context over the store's persons. `snapshot` is what an erasure of Carol that
fails must leave as it was. `ErasingCompleter` runs an erasure in place of a path's model
call, between its first read and its write, and `Contradicting` is a classify completer that
calls every pair a contradiction.

`ErasureContract` is the one erasure test suite (spec Milestones > M5: "the erasure test
suite passes"), written over the `Store` protocol and core's functions. Every adapter's tests
subclass it, as they do `StoreContract` and `ScopeLeakContract`, and override its `store`
fixture. Each test is one sentence of the spec's Erasure section; a failure on one adapter
alone is that adapter's bug, fixed in the adapter, never here.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hivewise_core.erasure import (
    PersonErasure,
    forget_person,
    forget_person_reported,
    forget_reported,
    message_lines,
    resolve_person,
)
from hivewise_core.errors import ErasedPerson, NotAuthorised, NotFound
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import SLACK_ANSWER, IngestContext, audit, tombstoned
from hivewise_core.keys import generate_private_key, public_key_text, sign_items
from hivewise_core.matching import close_question
from hivewise_core.models import Completer, Completion, FakeEmbedder, Usage
from hivewise_core.notifier import enqueue_notices, recall_due
from hivewise_core.owners import OwnersEntry, OwnersFile, route
from hivewise_core.records import KeyRecord, MessageKind, MessageState, NoticeKind, Principal
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    LinkType,
    QuestionState,
    Scope,
    Source,
    Status,
)
from hivewise_core.store import SEARCH_MAX, SearchHit, SearchQuery, Store
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_HUMAN,
    BOB,
    SOLO,
    T0,
    FakeClock,
    make_dispute,
    make_item,
    make_key,
    make_token,
)
from hivewise_core.testing.questions import make_question, question_context
from hivewise_core.testing.scope_leaks import ACME, PLATFORM

# Carol is defined once, by the scope-leak contract; it is re-exported here for the erasure
# tests, never redefined.
from hivewise_core.testing.scope_leaks import CAROL as CAROL
from hivewise_core.testing.sources import graph_of, notify, speaker_persons
from hivewise_core.testing.transport import FakeTransport, deliver
from hivewise_core.trust import compute_trust
from hivewise_core.withdrawal import forget_item, retract

# An unlinked speaker whose name normalises to Carol's confirmed speaker name "Carol C.".
SPOKEN = Author(person_id=None, display_name="carol c.", harvester_id="source:standup")


def context(store: Store, clock: FakeClock, owners: OwnersFile | None = None) -> IngestContext:
    """The server-side question context on `clock` over the store's persons, read now."""
    return question_context(clock, graph=graph_of(store), owners=owners)


def kept(
    store: Store,
    claim: str,
    *,
    author: Author = CAROL,
    scope: Scope = PLATFORM,
    status: Status = Status.ACTIVE,
) -> Item:
    """The author's item with `claim` in `scope`, stored at `status` (a candidate through
    `put_candidate`, every other status through `insert`); the item as stored."""
    item = make_item(status, claim=claim, author=author, scope=scope)
    if status is Status.CANDIDATE:
        store.put_candidate(item)
    else:
        store.insert([item], actor="seed")
    stored = store.get(item.core.id, SOLO)
    assert stored is not None
    return stored


def blocked(store: Store, claim: str, author: Author, scope: Scope = PLATFORM) -> bool:
    """Whether a tombstone blocks `claim` in `scope` for `author` (or for every author)."""
    return tombstoned(store, make_item(claim=claim, author=author, scope=scope))


def snapshot(store: Store) -> object:
    """What an erasure of Carol touches, as the store holds it now: each of her items' id and
    status, her Person record and whether she is erased, her keys, each of her tokens'
    `revoked_at`, the votes on her items and every vote of hers, her notices (dismissed
    included), every message addressed to her, in every state, and whether a tombstone
    blocks each of her claims."""
    person_id = "p3"
    items = sorted(
        store.items_of_person(person_id, names=["Carol C."]), key=lambda item: item.core.id
    )
    tokens = store.list_tokens(person_id)
    principals = [
        person_id,
        f"agent:{person_id}",
        *(f"{prefix}:{token.token_id}" for token in tokens for prefix in ("agent", "bot")),
    ]
    return (
        [(item.core.id, item.status) for item in items],
        store.get_person(person_id),
        store.is_erased(person_id),
        store.list_keys(person_id),
        [(token.token_id, token.revoked_at) for token in tokens],
        [store.list_votes(item.core.id) for item in items],
        store.votes_of(principals, person_id=person_id),
        store.list_notices(person_id, include_dismissed=True),
        store.list_messages(recipient=person_id),
        [blocked(store, item.core.claim, item.core.author, item.core.scope) for item in items],
    )


class ErasingCompleter:
    """`inner`, except that its first `complete_json` calls `erase()` once before answering.

    It stands in for a path's model call, which runs outside any batch, so `erase` (a
    `forget_person`) lands between the path's first read and its write."""

    def __init__(self, inner: Completer, erase: Callable[[], object]) -> None:
        self._inner = inner
        self._erase = erase
        self._erased = False
        self.model_id: str = inner.model_id

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if not self._erased:
            self._erased = True
            self._erase()
        return self._inner.complete_json(prompt, schema)


class Contradicting:
    """A classify completer: every `Classification` is a contradiction, and no item answers a
    `QuestionMatch`, each with no usage. Any other schema is a test error."""

    model_id = "erasure-contradicting"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        title = schema.get("title")
        if title == "Classification":
            return Completion(data={"label": "contradicts"}, usage=Usage())
        if title == "QuestionMatch":
            return Completion(data={"answers": False, "confidence": 0.0}, usage=Usage())
        raise AssertionError(f"Contradicting answers no {title} schema")


# --- the erasure suite --------------------------------------------------------------------------

# Two kept Slack replies' posts, `<channel>:<ts>`, as `record_answer` records them.
THREAD = "C0PLATFORM:1700000000.000100"
DIRECT = "D0ALICE:1700000001.000200"

CAROL_HUMAN = Principal(id="p3", person_id="p3", kind="human")


@dataclass
class Team:
    """What the `team` fixture wrote beside `speaker_persons()`: each person's enrolled key
    and its record, by person id, and the owners file every context of the suite reads,
    listing alice (p1) for `deploys`, the topic `make_item` gives every item."""

    keys: dict[str, tuple[Ed25519PrivateKey, KeyRecord]]
    owners: OwnersFile


def seed_erasure_team(store: Store) -> Team:
    """Store `speaker_persons()`, then a fresh key per person, each pair made and its record
    stored as `seed_team` makes them; the team."""
    for person in speaker_persons():
        store.put_person(person, actor="seed")
    keys: dict[str, tuple[Ed25519PrivateKey, KeyRecord]] = {}
    for person in speaker_persons():
        private = generate_private_key()
        record = make_key(person.person_id, public_key=public_key_text(private))
        store.put_key(record, actor="seed")
        keys[person.person_id] = (private, record)
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p1"])])
    return Team(keys=keys, owners=owners)


def _context(store: Store, clock: FakeClock, team: Team) -> IngestContext:
    """`context` over the team's owners file."""
    return context(store, clock, owners=team.owners)


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def _source(link: str, captured_at: datetime = T0) -> Source:
    return Source(type="session", link=link, excerpt="said so", captured_at=captured_at)


def _item(
    store: Store,
    claim: str,
    *,
    author: Author = CAROL,
    scope: Scope = PLATFORM,
    topics: Iterable[str] = ("deploys",),
) -> Item:
    """The author's active item with `claim` and `topics` in `scope`, inserted; as stored."""
    item = make_item(claim=claim, author=author, scope=scope, topics=list(topics))
    store.insert([item], actor="seed")
    return _got(store, item.core.id)


def _merged(
    store: Store, target: Item, author: Author, corroborator: str | None, link: str
) -> Item:
    """A copy by `author`, with its one source at `link`, merged into `target` and
    corroborated by `corroborator`; the copy as made (it has no row)."""
    copy = make_item(claim=f"{author.display_name}'s copy of it.", author=author)
    store.merge(
        target.core.id,
        copy.core.id,
        [_source(link)],
        corroborator,
        author=author,
        content_hash=copy.content_hash,
        actor="t",
    )
    return copy


def _copy(claim: str, author: Author, *, captured_at: datetime) -> Item:
    """A copy of `claim` in team:platform by `author`, approved on the server by alice, who
    reads the scope, with its one source captured at `captured_at`."""
    return make_item(
        Status.CANDIDATE,
        claim=claim,
        author=author,
        sources=[_source("session://again", captured_at)],
        approval=Approval(approver="p1", approved_at=captured_at),
    )


def _ingested(store: Store, used: IngestContext, item: Item) -> WriteResult:
    [result] = ingest(store, [item], actor="t", context=used)
    return result


def _hit_ids(hits: Iterable[SearchHit]) -> set[str]:
    return {hit.item.core.id for hit in hits}


def _audited(store: Store) -> list[tuple[str, str | None, str | None]]:
    return [(e.action, e.item_id, e.related_id) for e in store.query_audit()]


def _forget(
    store: Store, item_id: str, runner: str, used: IngestContext, *, everyone: bool = False
) -> object:
    """`kb forget <id>` (`--everyone` when `everyone`) run by `runner`."""
    return forget_item(
        store, item_id, person_id=runner, everyone=everyone, context=used, actor=runner
    )


def _erase(store: Store, used: IngestContext, runner: str = "p0") -> PersonErasure:
    """`kb forget --person p3`, erasing carol, run by `runner` (root, the admin, by default)."""
    return forget_person(store, "p3", runner=runner, context=used, actor=runner)


def _raises_runtime_error(*args: object, **kwargs: object) -> NoReturn:
    raise RuntimeError("down")


def _carols_world(store: Store, clock: FakeClock) -> Item:
    """What an erasure of carol touches: two items of hers, a token bound to her, her vote on
    alice's item, a notice to her about it and its message, delivered; alice's item."""
    kept(store, "Carol's platform claim.")
    kept(store, "Carol's org claim.", scope=ACME)
    alices = kept(store, "Alice's platform claim.", author=ALICE)
    store.put_token(make_token("person", "p3"), actor="seed")
    store.record_vote(alices.core.id, CAROL_HUMAN, "wrong", None, actor="seed")
    notify(store, alices, NoticeKind.CONTESTED, "p3", now=clock.now)
    enqueue_notices(store, now=clock.now, actor="t")
    assert deliver(store, FakeTransport(), clock.now).sent != []
    return alices


class ErasureContract:
    @pytest.fixture
    def embedder(self) -> FakeEmbedder:
        return FakeEmbedder(dimension=64)

    @pytest.fixture
    def clock(self) -> FakeClock:
        return FakeClock()

    @pytest.fixture
    def store(
        self, embedder: FakeEmbedder, clock: FakeClock
    ) -> Store:  # pragma: no cover - overridden
        raise NotImplementedError("adapter test module must override the store fixture")

    @pytest.fixture
    def team(self, store: Store) -> Team:
        """The store seeded with `speaker_persons()` and a key per person."""
        return seed_erasure_team(store)

    # --- kb forget <id> -------------------------------------------------------------------

    def test_forget_removes_the_row_its_entries_its_links_and_its_index_entries(
        self, store: Store, team: Team, clock: FakeClock, embedder: FakeEmbedder
    ) -> None:
        used = _context(store, clock, team)
        older = kept(
            store,
            "Deploys went out on Mondays before the freeze.",
            author=ALICE,
            status=Status.SUPERSEDED,
        )
        item = kept(store, "Deploys go out on Tuesdays after the freeze.")
        related = kept(store, "The freeze lifts on Monday night.", author=ALICE)
        store.link(item.core.id, LinkType.SUPERSEDES, older.core.id, actor="t")
        store.link(related.core.id, LinkType.RELATED, item.core.id, actor="t")
        copy = _merged(store, item, ALICE, "p1", "https://example.test/alice/1")
        store.record_vote(item.core.id, ALICE_HUMAN, "helpful", None, actor="seed")
        item_id, claim = item.core.id, item.core.claim
        twin = make_item(claim=claim)  # the same claim in the same scope, never stored
        vector = embedder.embed([claim])[0]
        every = set(Status)

        def found() -> dict[str, bool]:
            """Where the forgotten item is still found, surface by surface."""
            by_text = SearchQuery(text=claim, statuses=every, k=SEARCH_MAX)
            by_vector = SearchQuery(vector=vector, statuses=every, k=SEARCH_MAX)
            near = store.neighbours(twin, SEARCH_MAX, [str(PLATFORM)])
            others = (older, related)
            histories = [store.history(other.core.id, SOLO) for other in others]
            incoming = [store.links_to(other.core.id) for other in others]
            return {
                "row": store.get(item_id, SOLO) is not None,
                "text": item_id in _hit_ids(store.search(by_text, SOLO)),
                "vector": item_id in _hit_ids(store.search(by_vector, SOLO)),
                "neighbour": item_id in _hit_ids(near),
                "history": any(e.item_id == item_id for entries in histories for e in entries),
                "links_from": any(f == item_id for links in incoming for f, _ in links),
                "links_to": store.links_to(item_id) != [],
                "entries": store.merged_entry(copy.core.id) is not None,
                "votes": store.list_votes(item_id) != [],
            }

        before = found()
        assert all(before.values()), before

        _forget(store, item_id, "p3", used)

        after = found()
        assert not any(after.values()), after
        assert _got(store, older.core.id).status is Status.ACTIVE  # restored, and kept
        assert _got(store, related.core.id).links == []

    def test_forget_blocks_its_author_under_each_key_and_no_one_else(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        item = kept(store, "Carol's platform claim, to forget.")
        _forget(store, item.core.id, "p3", used)
        clock.tick(minutes=1)
        claim = item.core.claim
        renamed = Author(person_id="p3", display_name="Renamed", harvester_id="h3")
        unlinked = Author(person_id=None, display_name="CAROL", harvester_id="h9")
        for author in (CAROL, renamed, unlinked):
            result = _ingested(store, used, _copy(claim, author, captured_at=clock.now))
            assert (result.outcome, result.reason) == (WriteOutcome.BLOCKED, "tombstone"), author
        written = _ingested(store, used, _copy(claim, ALICE, captured_at=clock.now))
        assert written.outcome is WriteOutcome.WRITTEN
        assert _got(store, written.id).core.author == ALICE

    def test_forget_for_everyone_blocks_every_author_and_says_so(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        item = kept(store, "Carol's platform claim, forgotten for everyone.")
        report = forget_reported(
            store,
            item.core.id,
            person_id="p1",  # the listed expert
            everyone=True,
            reader=used.graph.reader("p1"),
            context=used,
            actor="p1",
        )
        assert report.command == "forget_everyone" and report.summary is not None
        assert report.summary.tombstones == 3  # her two author keys, and the author-free one
        clock.tick(minutes=1)
        unlinked = Author(person_id=None, display_name="Someone Else", harvester_id="h9")
        for author in (CAROL, ALICE, BOB, unlinked):
            copy = _copy(item.core.claim, author, captured_at=clock.now)
            result = _ingested(store, used, copy)
            assert (result.outcome, result.reason) == (WriteOutcome.BLOCKED, "tombstone"), author

    def test_a_merged_id_is_erased_from_its_target(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        target = kept(store, "Alice's platform claim.", author=ALICE)
        carols = _merged(store, target, CAROL, "p3", "https://example.test/carol/1")
        bobs = _merged(store, target, BOB, "p2", "https://example.test/bob/1")
        before = _got(store, target.core.id)
        votes = store.list_votes(target.core.id)
        trust_before = compute_trust(before, votes, authority=used.source_authority)
        assert store.get(carols.core.id, SOLO) is None  # a merged id has no row
        assert store.merged_entry(carols.core.id) is not None

        _forget(store, carols.core.id, "p3", used)

        after = _got(store, target.core.id)
        assert [entry.item_id for entry in after.merged_sources] == [bobs.core.id]
        assert [c.person_id for c in after.corroborated_by] == ["p2"]
        assert store.merged_entry(carols.core.id) is None
        unlinked = Author(person_id=None, display_name="Carol", harvester_id="h9")
        assert blocked(store, carols.core.claim, CAROL)
        assert blocked(store, carols.core.claim, unlinked)
        assert not blocked(store, carols.core.claim, ALICE)
        votes = store.list_votes(target.core.id)
        trust = compute_trust(after, votes, authority=used.source_authority)
        assert after.trust == trust and trust != trust_before
        assert ("forget_merged", carols.core.id, target.core.id) in _audited(store)

    def test_co_contributors_are_listed_and_notified_from_their_own_entry(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        item = kept(store, "Carol's platform claim, with co-contributors.")
        alices_link = "https://example.test/alice/said-so"
        _merged(store, item, ALICE, "p1", alices_link)
        _merged(store, item, BOB, "p2", "https://example.test/bob/said-so")  # reads no platform
        clock.tick(hours=1)

        report = forget_reported(
            store,
            item.core.id,
            person_id="p3",
            everyone=False,
            reader=used.graph.reader("p3"),
            context=used,
            actor="p3",
        )

        [view] = report.items
        assert view.shown
        assert (view.co_contributors, view.co_contributor_count) == (["Alice", "Bob"], 2)
        assert report.summary is not None and report.summary.notified == 1
        [notice] = store.list_notices("p1")
        assert (notice.kind, notice.item_id, notice.created_at) == (
            NoticeKind.CO_CONTRIBUTOR,
            None,
            clock.now,
        )
        assert (notice.source_link, notice.excerpt, notice.captured_at) == (
            alices_link,
            "said so",
            T0,
        )
        leaked = item.core.claim in notice.model_dump_json()
        assert not leaked
        assert store.list_notices("p2") == [] and store.list_notices("p3") == []

    # --- retraction -----------------------------------------------------------------------

    def test_a_retraction_blocks_only_copies_from_older_sources(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        item = kept(store, "Carol's platform claim, to retract.")  # its source captured at T0
        clock.tick(hours=1)
        retract(store, item.core.id, person_id="p3", context=used, actor="p3")
        retracted_at = clock.now
        clock.tick(minutes=1)
        claim = item.core.claim
        old = _copy(claim, CAROL, captured_at=retracted_at - timedelta(minutes=1))
        result = _ingested(store, used, old)
        assert (result.outcome, result.reason) == (WriteOutcome.BLOCKED, "tombstone")
        fresh = _ingested(store, used, _copy(claim, CAROL, captured_at=clock.now))
        assert fresh.outcome is WriteOutcome.WRITTEN
        assert _got(store, item.core.id).status is Status.RETRACTED

    # --- kb forget --person ---------------------------------------------------------------

    def test_a_person_is_erased_under_their_id_and_every_speaker_name(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        hers = kept(store, "Carol's own platform claim.")  # CAROL: linked, display name "Carol"
        spoken = kept(store, "Said in standup by an unlinked Carol C.", author=SPOKEN)
        target = kept(store, "Alice's platform claim.", author=ALICE)
        entry = make_item(claim="Restated in standup by an unlinked Carol C.", author=SPOKEN)
        store.merge(
            target.core.id,
            entry.core.id,
            entry.core.sources,
            None,
            author=SPOKEN,
            content_hash=entry.content_hash,
            signer_key_id=None,
            actor="t",
        )

        done = _erase(store, _context(store, clock, team))

        assert done.forgotten == sorted([hers.core.id, spoken.core.id])
        assert store.get(hers.core.id, SOLO) is None and store.get(spoken.core.id, SOLO) is None
        renamed = Author(person_id="p3", display_name="Renamed", harvester_id="h3")
        by_name = Author(person_id=None, display_name="CAROL C.", harvester_id="source:other")
        for claim in (hers.core.claim, spoken.core.claim):
            for author in (CAROL, renamed, by_name):
                assert blocked(store, claim, author), (claim, author)
            assert not blocked(store, claim, ALICE)  # another author may add it
        after = _got(store, target.core.id)
        assert entry.core.id not in [each.item_id for each in after.merged_sources]
        assert (target.core.id, entry.core.id) in done.unmerged
        assert blocked(store, entry.core.claim, SPOKEN)

    def test_their_own_entries_merged_into_their_rows_stay_blocked(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        a = kept(store, "Carol's platform claim.")
        b = make_item(claim="Carol's restatement, in other words.", author=CAROL)
        store.merge(
            a.core.id,
            b.core.id,
            b.core.sources,
            None,
            author=CAROL,
            content_hash=b.content_hash,
            signer_key_id=None,
            actor="t",
        )

        done = _erase(store, _context(store, clock, team))

        assert blocked(store, b.core.claim, CAROL)
        assert done.merged_forgotten == [(a.core.id, b.core.id)]
        assert ("forget_merged", b.core.id, a.core.id) in _audited(store)

    def test_they_are_removed_from_every_corroborated_by_list(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        # Controller ruling T10-1: the spec's "removes the person from every corroborated_by
        # list". Bob's entry, not carol's, is merged into alice's item with carol as its
        # corroborator, so only the corroboration step can take her off it.
        used = _context(store, clock, team)
        target = kept(store, "Alice's platform claim.", author=ALICE)
        bobs = _merged(store, target, BOB, "p3", "https://example.test/bob/corroborated")
        before = _got(store, target.core.id)
        assert [c.person_id for c in before.corroborated_by] == ["p3"]
        carol = store.get_person("p3")
        assert carol is not None
        plan = resolve_person(store, carol)
        assert [target_id for target_id, _ in plan.corroborations] == [target.core.id]
        assert plan.merged == []  # the entry is bob's, not hers
        trust_before = compute_trust(before, [], authority=used.source_authority)

        _erase(store, used)

        after = _got(store, target.core.id)
        assert "p3" not in [c.person_id for c in after.corroborated_by]
        assert [entry.item_id for entry in after.merged_sources] == [bobs.core.id]  # kept
        trust = compute_trust(after, [], authority=used.source_authority)
        assert after.trust == trust and trust != trust_before

    def test_their_record_keys_tokens_votes_and_notices_go(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        alices = kept(store, "Alice's platform claim.", author=ALICE)
        contested = kept(store, "Alice's contested platform claim.", author=ALICE)
        person_token, bot = make_token("person", "p3"), make_token("bot", None, owner="p3")
        for token in (person_token, bot):
            store.put_token(token, actor="seed")
        # Her own vote, and her tokens' (one bound to her, one she owns), beside bob's.
        theirs = {
            alices.core.id: [CAROL_HUMAN],
            contested.core.id: [
                Principal(id=f"agent:{person_token.token_id}", person_id="p3", kind="agent"),
                Principal(id=f"bot:{bot.token_id}", person_id=None, kind="agent"),
            ],
        }
        for item_id, voters in theirs.items():
            for voter in voters:
                store.record_vote(item_id, voter, "wrong", None, actor="seed")
        bob = Principal(id="p2", person_id="p2", kind="human")
        store.record_vote(contested.core.id, bob, "wrong", None, actor="seed")
        trust_before: dict[str, float] = {}
        for item in (alices, contested):
            votes = store.list_votes(item.core.id)
            trust_before[item.core.id] = compute_trust(item, votes, authority=used.source_authority)
            status = Status.CONTESTED if item is contested else None
            store.update_state(
                item.core.id, status=status, trust=trust_before[item.core.id], actor="seed"
            )
        notify(store, alices, NoticeKind.CONTESTED, "p3")
        alices_keys = store.list_keys("p1")
        assert [key.key_id for key in alices_keys] == [team.keys["p1"][1].key_id]
        clock.tick(hours=1)

        done = _erase(store, used)

        assert store.get_person("p3") is None and store.is_erased("p3")
        assert store.list_keys("p3") == [] and done.keys == [team.keys["p3"][1].key_id]
        for token in (person_token, bot):
            stored = store.get_token(token.token_id)
            assert stored is not None and stored.revoked_at == clock.now
        # Every vote of hers or her tokens' goes; bob's stays; trust is recomputed on each
        # item that lost one, and a contested item stays contested.
        assert done.votes == 3
        assert store.list_votes(alices.core.id) == []
        assert [vote.principal for vote in store.list_votes(contested.core.id)] == [bob]
        for item in (alices, contested):
            after = _got(store, item.core.id)
            votes = store.list_votes(item.core.id)
            trust = compute_trust(after, votes, authority=used.source_authority)
            assert after.trust == trust and trust != trust_before[item.core.id], item.core.claim
        assert _got(store, contested.core.id).status is Status.CONTESTED
        assert store.list_notices("p3", include_dismissed=True) == [] and done.notices == 1
        assert store.list_keys("p1") == alices_keys
        # The store refuses any write naming her again (ruling R10-1).
        again = make_key("p3", public_key=public_key_text(generate_private_key()))
        with pytest.raises(ErasedPerson):
            store.put_key(again, actor="t")
        with pytest.raises(ErasedPerson):
            store.record_vote(alices.core.id, CAROL_HUMAN, "helpful", None, actor="t")
        assert store.list_keys("p3") == [] and store.list_votes(alices.core.id) == []

    def test_their_candidates_go_and_their_held_items_follow_who_wrote_them(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        candidate = kept(store, "Carol's candidate, never approved.", status=Status.CANDIDATE)
        expired = kept(store, "Carol's expired candidate.", status=Status.EXPIRED)
        key = team.keys["p3"][1]

        def held(claim: str, author: Author) -> Item:
            item = make_item(
                Status.HELD,
                claim=claim,
                author=author,
                approval=Approval(approver="p3", approved_at=T0),
            ).replace(signer_key_id=key.key_id)
            store.insert([item], actor="seed")
            return item

        hers = held("Carol's held claim.", CAROL)
        alices = held("Alice's held claim, approved on Carol's device.", ALICE)

        done = _erase(store, _context(store, clock, team), runner="p3")

        assert done.discarded == sorted([candidate.core.id, expired.core.id])
        assert done.forgotten == [hers.core.id] and done.declined == [alices.core.id]
        for item in (candidate, expired, hers, alices):
            assert store.get(item.core.id, SOLO) is None
        assert blocked(store, hers.core.claim, CAROL)
        for item in (candidate, expired):
            assert not blocked(store, item.core.claim, CAROL)  # no tombstone
        assert not blocked(store, alices.core.claim, ALICE)  # declined: no tombstone

    def test_their_questions_go_their_duties_are_rerouted_and_answers_reopen(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        asked = make_question("When does the freeze end?", asker=CAROL, status=Status.ACTIVE)
        assigned = make_question(
            "Who signs off the org's deploys?",
            asker=BOB,
            scope=ACME,
            status=Status.ACTIVE,
            question_state=QuestionState(assigned_expert="p3"),
        )
        answered = make_question("When do deploys go out?", asker=ALICE, status=Status.ACTIVE)
        store.insert([asked, assigned, answered], actor="seed")
        a = kept(store, "Deploys go out on Tuesdays.", author=ALICE)
        b = kept(store, "Deploys go out on Wednesdays.", author=ALICE)
        dispute = make_dispute([a.core.id, b.core.id], owner="p3")
        store.open_dispute(dispute, actor="seed")
        answer = kept(store, "Deploys go out after the freeze.")
        with store.batch():
            close_question(
                store,
                _got(store, answered.core.id),
                answer,
                confirmer="p1",
                context=used,
                actor="p1",
            )
        assert _got(store, answered.core.id).status is Status.ANSWERED
        clock.tick(hours=1)

        done = _erase(store, used)

        assert store.get(asked.core.id, SOLO) is None and asked.core.id in done.forgotten
        state = _got(store, assigned.core.id).question_state
        assert state is not None and state.assigned_expert == "p1"
        assert assigned.core.id in done.questions_rerouted
        rerouted = store.get_dispute(dispute.id)
        assert rerouted is not None and rerouted.owner == "p1"
        assert done.disputes_rerouted == [dispute.id]
        assert _got(store, answered.core.id).status is Status.ACTIVE  # reopened
        assert store.list_notices("p3", include_dismissed=True) == []

    def test_a_push_from_an_erased_persons_key_is_rejected(  # Review Focus 1
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        # A member-push context built before the erasure, with carol still in its graph, so
        # only her missing key can reject the push.
        push = dataclasses.replace(context(store, clock), server_side=False)

        def signed(claim: str) -> Item:
            approval = Approval(approver="p3", approved_at=clock.now)
            item = make_item(Status.CANDIDATE, claim=claim, author=CAROL, approval=approval)
            [pushed] = sign_items([item], *team.keys["p3"])
            return pushed

        # Before the erasure, the same context and key write her push.
        first = _ingested(store, push, signed("Carol's push, before the erasure."))
        assert first.outcome is WriteOutcome.WRITTEN
        late = signed("Carol's push, signed on her device before the erasure.")

        _erase(store, _context(store, clock, team))

        result = _ingested(store, push, late)
        assert (result.outcome, result.reason) == (WriteOutcome.REJECTED, "unknown_key")
        assert store.get(late.core.id, SOLO) is None and store.get(first.id, SOLO) is None
        assert store.items_of_person("p3", names=["Carol C."]) == []
        assert ("reject_unknown_key", late.core.id, None) in _audited(store)

    # --- who may erase --------------------------------------------------------------------

    def test_who_may_run_each_command(self, store: Store, team: Team, clock: FakeClock) -> None:
        used = _context(store, clock, team)

        def refused(
            call: Callable[[], object], action: str, actor: str, item_id: str | None
        ) -> None:
            """The call is refused, with exactly one audit row: `action` by `actor`, naming
            `item_id` (None for `--person`, whose row names the stored person instead)."""
            audited = len(store.query_audit())
            with pytest.raises(NotAuthorised):
                call()
            rows = store.query_audit()
            assert len(rows) == audited + 1
            last = rows[-1]
            related = "p3" if item_id is None else None
            assert (last.action, last.actor, last.item_id, last.related_id) == (
                action,
                actor,
                item_id,
                related,
            )

        alices = _item(store, "Alice's deploys claim.", author=ALICE)
        carols = [_item(store, f"Carol's deploys claim number {n}.") for n in range(4)]
        bobs_in_hers = _item(
            store, "Bob's note in Carol's own scope.", author=BOB, scope=Scope.parse("person:p3")
        )
        billing = _item(store, "Alice's billing claim.", author=ALICE, topics=["billing"])
        for n in range(2):
            _item(store, f"Carol's billing claim number {n}.", topics=["billing"])
        # No one is listed for billing, so routing falls back to its top author, carol.
        fallback = route(
            topics=["billing"],
            scope=str(PLATFORM),
            item_scopes=[str(PLATFORM)],
            owners=used.owners,
            graph=used.graph,
            store=store,
        )
        assert fallback.owner == "p3"

        def forgets(item: Item, runner: str, everyone: bool = False) -> Callable[[], object]:
            return lambda: _forget(store, item.core.id, runner, used, everyone=everyone)

        def erases(runner: str) -> Callable[[], object]:
            return lambda: _erase(store, used, runner=runner)

        forget = "refused_forget"
        refused(forgets(billing, "p3"), forget, "p3", billing.core.id)  # the routing fallback
        refused(forgets(alices, "p3"), forget, "p3", alices.core.id)  # another reader
        refused(forgets(alices, "p2"), forget, "p2", alices.core.id)  # one who reads nothing
        # --everyone: neither the author nor the person of a person scope.
        for item, runner in ((carols[0], "p3"), (bobs_in_hers, "p3"), (alices, "p3")):
            refused(forgets(item, runner, everyone=True), forget, runner, item.core.id)
        for runner in ("p1", "p2", "p4"):  # --person: no one but carol or an admin
            refused(erases(runner), "refused_forget_person", runner, None)
        for item in (alices, billing, carols[0], bobs_in_hers):
            assert _got(store, item.core.id) == item
        assert store.get_person("p3") is not None

        allowed = [
            (alices, "p1", False),  # the author
            (carols[0], "p1", False),  # an eligible listed expert
            (bobs_in_hers, "p3", False),  # the person of a person scope
            (carols[1], "p0", False),  # an admin
            (carols[2], "p1", True),  # --everyone: the listed expert
            (carols[3], "p0", True),  # --everyone: an admin
        ]
        for item, runner, everyone in allowed:
            forgets(item, runner, everyone)()
            assert store.get(item.core.id, SOLO) is None, (item.core.claim, runner)
        forget_person(store, "p4", runner="p0", context=used, actor="p0")  # --person: an admin
        erases("p3")()  # --person: that person
        assert store.get_person("p4") is None and store.get_person("p3") is None

    # --- the surfaces ---------------------------------------------------------------------

    def test_messages_are_recalled_then_deleted_or_listed(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)

        def kinds(item: Item) -> list[tuple[str, str]]:
            messages = store.list_messages(names_item=item.core.id)
            return sorted((m.kind.value, m.state.value) for m in messages)

        def recalled(claim: str, post: str) -> Item:
            """Carol's item with a delivered notice message to alice and a kept Slack reply at
            `post`, each recalled once she forgets it; the item."""
            clock.tick(hours=1)
            item = kept(store, claim)
            notify(store, item, NoticeKind.CONTESTED, "p1", now=clock.now)
            enqueue_notices(store, now=clock.now, actor="t")
            assert deliver(store, FakeTransport(), clock.now).sent != []
            audit(
                store,
                action=SLACK_ANSWER,
                item_id=item.core.id,
                actor="p1",
                related_id=post,
                now=clock.now,
            )
            assert kinds(item) == [(MessageKind.NOTICE.value, MessageState.SENT.value)]
            _forget(store, item.core.id, "p3", used)
            assert kinds(item) == [
                (MessageKind.APP_REPLY.value, MessageState.RECALL.value),
                (MessageKind.NOTICE.value, MessageState.RECALL.value),
            ]
            return item

        deleted = recalled("Carol's platform claim, whose messages go.", THREAD)
        transport = FakeTransport()
        recall_due(store, transport, now=clock.now, actor="worker")
        assert sorted(transport.deleted) == sorted(["fake-1", f"slack:{THREAD}"])
        assert kinds(deleted) == [
            (MessageKind.APP_REPLY.value, MessageState.DELETED.value),
            (MessageKind.NOTICE.value, MessageState.DELETED.value),
        ]

        listed = recalled("Carol's platform claim, whose messages stay.", DIRECT)
        keeps = FakeTransport()
        keeps.undeletable = True
        recall_due(store, keeps, now=clock.now, actor="worker")
        assert keeps.deleted == []
        lines = message_lines(store, reader=used.graph.reader("p1"), item_ids=[listed.core.id])
        assert sorted((line.kind.value, line.state.value, line.ref) for line in lines) == [
            (MessageKind.APP_REPLY.value, MessageState.UNDELETABLE.value, f"slack:{DIRECT}"),
            (MessageKind.NOTICE.value, MessageState.UNDELETABLE.value, "fake-1"),
        ]

    def test_the_audit_log_keeps_ids_only(self, store: Store, team: Team, clock: FakeClock) -> None:
        used = _context(store, clock, team)
        forgotten = kept(store, "Carol's claim, forgotten by her.")
        everyone = kept(store, "Carol's claim, forgotten for everyone.")
        retracted = kept(store, "Carol's claim, retracted by her.")
        target = kept(store, "Alice's claim, with merged copies.", author=ALICE)
        bobs = _merged(store, target, BOB, "p2", "https://example.test/bob/copy")
        carols = _merged(store, target, CAROL, "p3", "session://carol/copy")
        spoken = kept(store, "Said in standup by an unlinked Carol C.", author=SPOKEN)
        store.put_token(make_token("person", "p3"), actor="seed")
        clock.tick(hours=1)

        _forget(store, forgotten.core.id, "p3", used)
        _forget(store, everyone.core.id, "p0", used, everyone=True)
        retract(store, retracted.core.id, person_id="p3", context=used, actor="p3")
        _forget(store, bobs.core.id, "p2", used)  # a merged id
        _erase(store, used)

        # Every erasure is in the log, by id, so an empty log cannot pass.
        expected = {
            ("forget", forgotten.core.id, None),
            ("forget", everyone.core.id, None),
            ("retract", retracted.core.id, None),
            ("forget_merged", bobs.core.id, target.core.id),
            ("forget", spoken.core.id, None),
            ("forget_merged", carols.core.id, target.core.id),
            ("forget_person", None, "p3"),
            ("delete_person", None, "p3"),
        }
        assert expected <= set(_audited(store)), expected - set(_audited(store))
        stones = [stone.keyed_hash for stone in store.tombstones_since(T0 - timedelta(days=1))]
        assert stones
        rows = (forgotten, everyone, retracted, target, bobs, carols, spoken)
        words = [
            *(item.core.claim for item in rows),
            *(item.content_hash for item in rows),
            *stones,
            "carol",  # her normalised name, which every spelling below contains
            "carol c.",
            "alice",
            "bob",
            "https://",
            "session://",
        ]
        texts = [
            field.casefold()
            for e in store.query_audit()
            for field in (e.actor, e.action, e.item_id, e.related_id, e.on_behalf_of)
            if field is not None
        ]
        leaked = any(word.casefold() in text for text in texts for word in words)
        assert not leaked

    def test_a_report_shows_text_only_for_scopes_its_runner_reads(
        self, store: Store, team: Team, clock: FakeClock
    ) -> None:
        used = _context(store, clock, team)
        readable = kept(store, "Carol's platform claim, read by her.")
        alices = kept(
            store, "Alice's note in her own scope.", author=ALICE, scope=Scope.parse("person:p1")
        )
        hers = [
            kept(store, "Carol's org claim, erased by the admin.", scope=ACME),
            kept(store, "Carol's own note.", scope=Scope.parse("person:p3")),
        ]

        shown = forget_reported(
            store,
            readable.core.id,
            person_id="p3",
            everyone=False,
            reader=used.graph.reader("p3"),
            context=used,
            actor="p3",
        )
        [view] = shown.items
        assert (view.shown, view.claim, view.scope) == (True, readable.core.claim, str(PLATFORM))

        root = used.graph.reader("p0")  # an admin who reads no scope
        by_admin = forget_reported(
            store,
            alices.core.id,
            person_id="p0",
            everyone=False,
            reader=root,
            context=used,
            actor="p0",
        )
        person = forget_person_reported(
            store, "p3", runner="p0", reader=root, context=used, actor="p0"
        )
        assert [v.item_id for v in by_admin.items] == [alices.core.id]
        assert sorted(v.item_id for v in person.items) == sorted(i.core.id for i in hers)
        views = [*by_admin.items, *person.items]
        hidden = [(v.shown, v.how, v.claim, v.scope) for v in views]
        assert hidden == [(False, "erased", None, None)] * len(views)
        texts = [
            *(item.core.claim for item in (alices, *hers)),
            "person:p1",
            "person:p3",
            str(ACME),
            "session://",
        ]
        dumped = by_admin.model_dump_json() + person.model_dump_json()
        leaked = any(text in dumped for text in texts)
        assert not leaked

    # --- atomicity ------------------------------------------------------------------------

    def test_an_erasure_that_fails_writes_nothing(  # Review Focus 3
        self, store: Store, team: Team, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        alices = _carols_world(store, clock)
        assert [m.state for m in store.list_messages(recipient="p3")] == [MessageState.SENT]
        used = _context(store, clock, team)

        def held() -> object:
            """Every row, record and message the erasure would change, as stored now."""
            return (
                snapshot(store),
                _got(store, alices.core.id),
                store.list_messages(),
                len(store.query_audit()),
            )

        before = held()
        # delete_person is step 4's last write, after every item write.
        monkeypatch.setattr(store, "delete_person", _raises_runtime_error)
        with pytest.raises(RuntimeError):
            _erase(store, used)
        assert held() == before

    def test_an_erasure_run_again_completes_and_a_third_finds_no_one(
        self, store: Store, team: Team, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        alices = _carols_world(store, clock)
        used = _context(store, clock, team)
        monkeypatch.setattr(store, "delete_person", _raises_runtime_error)
        with pytest.raises(RuntimeError):
            _erase(store, used)
        monkeypatch.undo()
        assert store.get_person("p3") is not None and not store.is_erased("p3")
        [sent] = store.list_messages(recipient="p3")
        assert (sent.kind, sent.state) == (MessageKind.NOTICE, MessageState.SENT)

        done = _erase(store, used)

        assert len(done.forgotten) == 2 and done.votes == 1 and done.notices == 1
        # Her delivered direct message is retired: recalled, for the worker to delete.
        retired = store.get_message(sent.id)
        assert retired is not None and retired.state is MessageState.RECALL
        assert done.retired == [sent.id]
        assert store.get_person("p3") is None and store.is_erased("p3")
        assert store.items_of_person("p3", names=["Carol C."]) == []
        assert store.list_votes(alices.core.id) == []
        for runner in ("p0", "p3"):
            with pytest.raises(NotFound):
                forget_person(store, "p3", runner=runner, context=used, actor=runner)
