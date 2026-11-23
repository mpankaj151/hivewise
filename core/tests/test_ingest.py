"""The ingest write path: the id pre-step, step 1 (verify and authorise), the tombstone check,
exact-duplicate merge, classify and act per pair, and write of approved items."""

import dataclasses
import functools
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ulid import ULID

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import Config, build_classifier
from hivewise_core.disputes import open_or_join
from hivewise_core.errors import CandidateError, StoreError
from hivewise_core.ingest import (
    WriteOutcome,
    WriteResult,
    ingest,
    recheck,
    write_approved,
)
from hivewise_core.ingest_context import (
    DISAGREEMENT,
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    IngestContext,
    is_kb_ask,
    is_team_source,
    knowledge_holders,
    notice_for_item,
    post_notice,
    source_harvester_id,
    source_name,
    tombstoned,
)
from hivewise_core.keys import (
    generate_private_key,
    public_key_text,
    sign_core,
    sign_items,
    verify_core,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage, data_payload
from hivewise_core.owners import OwnersFile
from hivewise_core.records import (
    KeyRecord,
    Notice,
    NoticeKind,
    Person,
    Principal,
    TombstoneKind,
    keyed_hash,
)
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Link,
    LinkType,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.serving import kb_search
from hivewise_core.store import InsertResult, Reader, SearchHit, Store
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_PERSON,
    BOB,
    BOB_PERSON,
    PLATFORM,
    SOLO,
    T0,
    FakeClock,
    make_item,
    make_key,
)
from hivewise_core.testing.questions import make_question, propose
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY
from hivewise_sqlite.store import SqliteStore

JUNE1 = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
JUNE8 = datetime(2026, 6, 8, 9, 0, tzinfo=UTC)
JUNE15 = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)
JUNE29 = datetime(2026, 6, 29, 9, 0, tzinfo=UTC)
CALL = Usage(prompt_tokens=40, completion_tokens=5)  # what each scripted classify call costs
ACME = Scope(kind="org", id="acme")  # the one scope both fixture persons read


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    embedder = FakeEmbedder(dimension=64)
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    sqlite = SqliteStore(":memory:", embedder, clock=clock)
    yield sqlite
    sqlite.close()


def approved(store: Store, **core_overrides: Any) -> Item:
    """A candidate put into the store and approved by its author, as review would leave it."""
    candidate = make_item(Status.CANDIDATE, **core_overrides)
    store.put_candidate(candidate)
    author = candidate.core.author
    return store.approve(candidate.core.id, author.person_id or author.harvester_id)


_approved_candidate = approved


@functools.cache
def _private_key(person_id: str) -> Ed25519PrivateKey:
    """One device key per person for the whole module; each store enrols it on first use."""
    return generate_private_key()


def _enrolled(store: Store, person_id: str) -> tuple[Ed25519PrivateKey, KeyRecord]:
    """The person's key, enrolled in `store` once: a key id is never re-put."""
    key = _private_key(person_id)
    record = make_key(person_id, public_key=public_key_text(key))
    stored = store.get_key(record.key_id)
    if stored is None:
        store.put_key(record, actor="test")
        return key, record
    return key, stored


def _signed(store: Store, item: Item) -> Item:
    """The approved item signed by its approver's enrolled key, as a member push carries it."""
    assert item.core.approval is not None
    [signed] = sign_items([item], *_enrolled(store, item.core.approval.approver))
    return signed


def _context(
    store: Store,
    clock: FakeClock,
    *,
    label: str = "unrelated",
    classifier: ClassifyRole | None = None,
    server_side: bool = False,
    extra: Mapping[str, Sequence[str]] | None = None,
) -> IngestContext:
    """A context over Alice and Bob, plus the `extra` scopes it grants them, on the store's
    clock; it classifies with `classifier`, else answers `label` to every pair."""
    return IngestContext(
        classifier=_scripted(label) if classifier is None else classifier,
        shortlist_k=10,
        graph=ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON], extra=extra),
        owners=OwnersFile.empty(),
        server_side=server_side,
        now=clock,
    )


def _actions(store: Store, item_id: str) -> list[str]:
    return [event.action for event in store.query_audit(item_id=item_id)]


def _write_active(store: Store, *, flags: Sequence[str] = (), **core_overrides: Any) -> Item:
    """An item already kept: written active, with `flags`."""
    item = make_item(Status.ACTIVE, **core_overrides).model_copy(update={"flags": list(flags)})
    store.insert([item], actor="ingest")
    return item


class _Repeating:
    """A classify completer that gives the same answer on every call, and counts the calls."""

    model_id = "repeating"

    def __init__(self, answer: dict[str, Any]) -> None:
        self._answer = answer
        self.calls = 0

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.calls += 1
        return Completion(data=dict(self._answer), usage=CALL)


class _ByExistingClaim:
    """A classify completer that answers by the existing item's claim: one label per neighbour."""

    model_id = "by-existing-claim"

    def __init__(self, labels: dict[str, str]) -> None:
        self._labels = labels

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        existing = json.loads(data_payload(prompt))["existing"]["claim"]
        return Completion(data={"label": self._labels[existing]}, usage=CALL)


def _scripted(label: str) -> ClassifyRole:
    return ClassifyRole(_Repeating({"label": label}), TokenBudget("classify", None))


def _got(store: Store, item_id: str) -> Item:
    got = store.get(item_id, SOLO)
    assert got is not None
    return got


def test_write_approved_writes_a_new_item_active(store: Store) -> None:
    item = approved(store)
    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.WRITTEN)
    ]
    got = store.get(item.core.id, PLATFORM)
    assert got is not None and got.status == Status.ACTIVE
    assert got.core == item.core and got.core.approval is not None
    assert store.list_candidates("p1") == []


@pytest.mark.parametrize(
    ("author", "corroborators"), [(ALICE, []), (BOB, ["p2"])], ids=["same-author", "other-author"]
)
def test_write_approved_merges_an_exact_duplicate_and_discards_the_candidate(
    store: Store, author: Author, corroborators: list[str]
) -> None:
    target = make_item()
    store.insert([target], actor="ingest")
    source = Source(type="session", link="session://2", excerpt="tuesday deploys", captured_at=T0)
    dup = approved(store, claim="deploys happen on TUESDAY", author=author, sources=[source])
    assert dup.content_hash == target.content_hash

    assert write_approved(store, [dup], actor="p1") == [
        WriteResult(id=dup.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)
    ]
    got = store.get(target.core.id, PLATFORM)
    assert got is not None and got.status == Status.ACTIVE
    assert [(m.item_id, m.author, m.content_hash, m.source) for m in got.merged_sources] == [
        (dup.core.id, author, dup.content_hash, source)
    ]
    assert [c.person_id for c in got.corroborated_by] == corroborators
    assert store.get(dup.core.id, PLATFORM) is None
    assert store.list_candidates(author.person_id or "") == []


def test_write_approved_merges_into_the_lowest_id_when_several_match(store: Store) -> None:
    first, second = sorted([make_item(), make_item()], key=lambda i: i.core.id)
    store.insert([second, first], actor="ingest")
    dup = approved(store, author=BOB)
    [result] = write_approved(store, [dup], actor="p2")
    assert result.outcome == WriteOutcome.MERGED and result.target_id == first.core.id


@pytest.mark.parametrize(
    "key", ["person:p1", "name:alice", None], ids=["person", "name", "everyone"]
)
def test_write_approved_blocks_tombstoned_claims_under_all_three_keys(
    store: Store, key: str | None
) -> None:
    item = approved(store)
    secret = store.get_meta().secret
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, item.content_hash, "person:p2"), TombstoneKind.FORGET
    )
    assert not tombstoned(store, item)  # another author's tombstone does not block Alice
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, item.content_hash, key), TombstoneKind.FORGET
    )
    assert tombstoned(store, item)

    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone")
    ]
    # A tombstone match is an ingest rejection too: audited, then the candidate discarded.
    assert _actions(store, item.core.id)[-2:] == ["reject_tombstone", "discard_candidate"]
    assert store.get(item.core.id, PLATFORM) is None
    assert store.list_candidates("p1") == []
    assert store.find_by_content_hash(item.content_hash, "team:platform") == []


def test_write_approved_refuses_unapproved_candidates(store: Store) -> None:
    good = approved(store)
    unapproved = make_item(Status.CANDIDATE, claim="Releases freeze on Friday.")
    store.put_candidate(unapproved)
    active = make_item(claim="On-call rotates weekly.")
    for bad in (unapproved, active):
        with pytest.raises(CandidateError) as raised:
            write_approved(store, [good, bad], actor="p1")
        assert bad.core.id in str(raised.value) and bad.core.claim not in str(raised.value)
    # Validation runs before any write, so the approved item ahead of the bad one is untouched.
    pending = {c.core.id: c for c in store.list_candidates("p1")}
    assert set(pending) == {good.core.id, unapproved.core.id}
    assert pending[good.core.id].core.approval is not None
    assert store.get(active.core.id, PLATFORM) is None


def test_write_approved_resend_is_noop(store: Store) -> None:
    item = approved(store)
    write_approved(store, [item], actor="p1")
    assert write_approved(store, [item], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.NOOP)
    ]
    [live] = store.find_by_content_hash(item.content_hash, "team:platform")
    assert live.core.id == item.core.id and live.merged_sources == []


def test_write_approved_reports_an_insert_rejection(store: Store) -> None:
    item = approved(store)
    changed = item.model_copy(update={"core": item.core.model_copy(update={"topics": ["other"]})})
    assert write_approved(store, [changed], actor="p1") == [
        WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason="id_conflict")
    ]
    # A rejection is final, so the candidate is discarded and never shows as pending write.
    assert store.list_candidates("p1") == []
    assert store.get(item.core.id, PLATFORM) is None


def test_insert_failure_leaves_the_candidate_approved(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, third = (
        approved(store, claim=claim)
        for claim in (
            "Deploys happen on Tuesday.",
            "Releases freeze on Friday.",
            "CI runs nightly.",
        )
    )
    real_insert = store.insert

    def failing_insert(items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        if any(i.core.id == second.core.id for i in items):
            raise StoreError("the embedder is unreachable")
        return real_insert(items, actor=actor)

    monkeypatch.setattr(store, "insert", failing_insert)
    with pytest.raises(StoreError, match="unreachable"):
        write_approved(store, [first, second, third], actor="p1")
    written = store.get(first.core.id, PLATFORM)
    assert written is not None and written.status == Status.ACTIVE
    pending = {c.core.id: c for c in store.list_candidates("p1")}
    assert set(pending) == {second.core.id, third.core.id}
    assert all(c.core.approval is not None for c in pending.values())

    # The queue retries the pending writes once the failure clears.
    monkeypatch.undo()
    assert [r.outcome for r in write_approved(store, [second, third], actor="p1")] == [
        WriteOutcome.WRITTEN,
        WriteOutcome.WRITTEN,
    ]


@pytest.mark.parametrize("older_from", [JUNE1, JUNE8], ids=["older", "same-valid-from"])
def test_supersedes_newer_candidate_supersedes_the_neighbour(
    store: Store, clock: FakeClock, older_from: datetime
) -> None:
    # A tie in valid_from makes the candidate the newer one, so it supersedes.
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=older_from)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8))
    results = ingest(store, [cand], actor="a", context=_context(store, clock, label="supersedes"))
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c, o = _got(store, cand.core.id), _got(store, older.core.id)
    assert (c.status, c.valid_to) == (Status.ACTIVE, None)
    assert c.links == [Link(type=LinkType.SUPERSEDES, to_id=older.core.id)]
    assert (o.status, o.valid_to, o.links) == (Status.SUPERSEDED, JUNE8, [])
    assert ("supersede", older.core.id) in [(e.action, e.item_id) for e in store.query_audit()]


def test_late_arriving_older_item_is_written_superseded(store: Store, clock: FakeClock) -> None:
    newer = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE8)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE1))
    ingest(store, [cand], actor="a", context=_context(store, clock, label="supersedes"))
    assert _got(store, cand.core.id).status is Status.SUPERSEDED
    assert _got(store, cand.core.id).valid_to == newer.core.valid_from
    assert _got(store, cand.core.id).links == []
    n = _got(store, newer.core.id)
    assert (n.status, n.valid_to) == (Status.ACTIVE, None)
    assert n.links == [Link(type=LinkType.SUPERSEDES, to_id=cand.core.id)]


def test_candidate_between_two_supersedes_neighbours(store: Store, clock: FakeClock) -> None:
    # A@JUNE1, B@JUNE15, candidate@JUNE8 supersedes A and is superseded by B.
    a = _write_active(store, claim="Deploys on Monday.", valid_from=JUNE1)
    b = _write_active(store, claim="Deploys on Wednesday.", valid_from=JUNE15)
    later = _write_active(store, claim="Deploys on Thursday.", valid_from=JUNE29)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8))
    ingest(store, [cand], actor="a", context=_context(store, clock, label="supersedes"))
    c = _got(store, cand.core.id)
    # The nearest newer neighbour ends the candidate, not the latest one.
    assert c.status is Status.SUPERSEDED and c.valid_to == b.core.valid_from
    assert c.links == [Link(type=LinkType.SUPERSEDES, to_id=a.core.id)]
    assert _got(store, a.core.id).status is Status.SUPERSEDED  # candidate superseded A
    assert _got(store, a.core.id).valid_to == cand.core.valid_from
    for newer in (b, later):
        n = _got(store, newer.core.id)
        assert (n.status, n.valid_to) == (Status.ACTIVE, None)
        assert n.links == [Link(type=LinkType.SUPERSEDES, to_id=cand.core.id)]


def test_contradicts_disputes_both_and_opens_one_dispute(store: Store, clock: FakeClock) -> None:
    other = _write_active(store, claim="The cache TTL is 60 seconds.")
    cand = _signed(store, _approved_candidate(store, claim="The cache TTL is 300 seconds."))
    results = ingest(store, [cand], actor="a", context=_context(store, clock, label="contradicts"))
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c, o = _got(store, cand.core.id), _got(store, other.core.id)
    # Nothing is superseded: both stay live and disputed, recorded in one dispute rather than
    # by M2b's related links and disagreement flag.
    assert (c.status, c.valid_to) == (o.status, o.valid_to) == (Status.DISPUTED, None)
    assert c.links == o.links == [] and c.flags == o.flags == []
    [dispute] = store.list_disputes()
    assert sorted(dispute.item_ids) == sorted([cand.core.id, other.core.id])
    # Alice is the one reader of team:platform, so the dispute is hers.
    assert (dispute.scope, dispute.owner, dispute.opened_at) == ("team:platform", "p1", clock.now)


def test_two_neighbours_each_get_their_own_action(store: Store, clock: FakeClock) -> None:
    a = _write_active(store, claim="Deploys need a green build.", valid_from=JUNE1)
    b = _write_active(store, claim="Deploys run on Tuesday.", valid_from=JUNE1)
    cand = _signed(
        store, _approved_candidate(store, claim="Deploys run on Friday.", valid_from=JUNE8)
    )
    labels = {a.core.claim: "refines", b.core.claim: "supersedes"}
    role = ClassifyRole(_ByExistingClaim(labels), TokenBudget("classify", None))
    ingest(store, [cand], actor="a", context=_context(store, clock, classifier=role))
    c = _got(store, cand.core.id)
    assert (c.status, c.valid_to) == (Status.ACTIVE, None)
    assert {(link.type, link.to_id) for link in c.links} == {
        (LinkType.REFINES, a.core.id),
        (LinkType.SUPERSEDES, b.core.id),
    }
    refined, superseded = _got(store, a.core.id), _got(store, b.core.id)
    assert (refined.status, refined.valid_to, refined.links) == (Status.ACTIVE, None, [])
    assert (superseded.status, superseded.valid_to, superseded.links) == (
        Status.SUPERSEDED,
        JUNE8,
        [],
    )


def test_duplicate_terminates_and_merges(store: Store, clock: FakeClock) -> None:
    first = _write_active(store, claim="Deploys run on Tuesday.")
    second = _write_active(store, claim="Deploys run on Tuesdays.")
    cand = _signed(
        store, _approved_candidate(store, claim="Deploys run every Tuesday.", author=BOB)
    )
    hits = store.neighbours(cand, 10, ["team:platform"])
    assert len(hits) == 2
    top = hits[0].item
    completer = _Repeating({"label": "duplicate"})
    role = ClassifyRole(completer, TokenBudget("classify", None))
    # Bob approves into team:platform, so the context grants him the scope.
    context = _context(store, clock, classifier=role, extra={"p2": ["team:platform"]})

    assert ingest(store, [cand], actor="p2", context=context) == [
        WriteResult(id=cand.core.id, outcome=WriteOutcome.MERGED, target_id=top.core.id)
    ]
    assert completer.calls == 1  # terminal: the second pair is never classified
    assert store.get(cand.core.id, SOLO) is None and store.list_candidates("p2") == []
    merged = _got(store, top.core.id)
    assert [m.item_id for m in merged.merged_sources] == [cand.core.id]
    assert [c.person_id for c in merged.corroborated_by] == ["p2"]
    for kept in (first, second):
        got = _got(store, kept.core.id)
        assert (got.status, got.valid_to, got.links, got.flags) == (Status.ACTIVE, None, [], [])


def test_a_contradiction_leaves_every_flag_as_it_was(store: Store, clock: FakeClock) -> None:
    flagged = _write_active(store, claim="The cache TTL is 60 seconds.", flags=["low_confidence"])
    # An M2b flag on an item with no partner is no dispute; a new contradiction writes none.
    already = _write_active(
        store, claim="The cache TTL is 90 seconds.", flags=[DISAGREEMENT, "low_confidence"]
    )
    candidate = make_item(Status.CANDIDATE, claim="The cache TTL is 300 seconds.").model_copy(
        update={"flags": ["redaction_unverified"]}
    )
    store.put_candidate(candidate)
    cand = _signed(store, store.approve(candidate.core.id, "p1"))
    ingest(store, [cand], actor="a", context=_context(store, clock, label="contradicts"))
    assert _got(store, flagged.core.id).flags == ["low_confidence"]
    assert _got(store, already.core.id).flags == [DISAGREEMENT, "low_confidence"]
    assert _got(store, cand.core.id).flags == ["redaction_unverified"]
    # Contradicted twice, the candidate is named once in the one dispute of all three.
    [dispute] = store.list_disputes()
    assert sorted(dispute.item_ids) == sorted(i.core.id for i in (flagged, already, cand))
    for item in (flagged, already, cand):
        assert _got(store, item.core.id).status is Status.DISPUTED


def test_offline_classifier_writes_plainly(store: Store, clock: FakeClock) -> None:
    other = _write_active(store, claim="Deploys run on Tuesday.")
    before = _got(store, other.core.id)
    cand = _signed(store, _approved_candidate(store, claim="Deploys run on Friday."))
    classifier = build_classifier(Config())
    results = ingest(
        store, [cand], actor="a", context=_context(store, clock, classifier=classifier)
    )
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c = _got(store, cand.core.id)
    assert (c.status, c.valid_to, c.links, c.flags) == (Status.ACTIVE, None, [], [])
    assert _got(store, other.core.id) == before
    assert classifier.budget.spent > 0  # a "fake" role is never capped, but its spend counts


def test_tombstone_and_exact_duplicate_settle_before_any_classify_call(
    store: Store, clock: FakeClock
) -> None:
    live = _write_active(store)
    _write_active(store, claim="Deploys need a green build.")
    duplicate = _signed(store, approved(store, claim="deploys happen on TUESDAY", author=BOB))
    forgotten = _signed(store, approved(store, claim="Releases freeze on Friday."))
    secret = store.get_meta().secret
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, forgotten.content_hash, None), TombstoneKind.FORGET
    )
    completer = _Repeating({"label": "supersedes"})
    role = ClassifyRole(completer, TokenBudget("classify", None))
    context = _context(store, clock, classifier=role, extra={"p2": ["team:platform"]})
    assert ingest(store, [duplicate, forgotten], actor="a", context=context) == [
        WriteResult(id=duplicate.core.id, outcome=WriteOutcome.MERGED, target_id=live.core.id),
        WriteResult(id=forgotten.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone"),
    ]
    assert completer.calls == 0
    assert _got(store, live.core.id).status is Status.ACTIVE


def test_pair_actions_apply_only_to_a_fresh_write(store: Store, clock: FakeClock) -> None:
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8))
    ingest(store, [cand], actor="a", context=_context(store, clock, label="unrelated"))
    # A resend writes nothing new, so its pairs change nothing either.
    results = ingest(store, [cand], actor="a", context=_context(store, clock, label="supersedes"))
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.NOOP)]
    assert _got(store, older.core.id).status is Status.ACTIVE
    assert _got(store, cand.core.id).links == []


def test_a_candidate_written_superseded_opens_no_dispute(store: Store, clock: FakeClock) -> None:
    newer = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE8)
    other = _write_active(store, claim="Deploys on Monday.", valid_from=JUNE1)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE1))
    labels = {newer.core.claim: "supersedes", other.core.claim: "contradicts"}
    ingest(store, [cand], actor="a", context=_context(store, clock, classifier=_by_claim(labels)))
    # A superseded item is never in a dispute, so its contradiction opens none.
    assert _got(store, cand.core.id).status is Status.SUPERSEDED
    assert _got(store, other.core.id).status is Status.ACTIVE
    assert store.list_disputes(open_only=False) == []


@pytest.mark.parametrize("superseder", ["cross-scope", "same-scope"])
def test_superseding_a_disputed_item_removes_it_from_the_dispute_and_closes_a_pair(
    store: Store, clock: FakeClock, superseder: str
) -> None:
    a = _write_active(store, claim="Retention is 30 days.")
    b = _write_active(store, claim="Retention is 60 days.")
    labels = {a.core.claim: "supersedes", b.core.claim: "unrelated"}
    context = _context(store, clock, classifier=_by_claim(labels))  # b is never superseded
    dispute = open_or_join(store, a, b, context=context, actor="t")
    clock.tick(hours=1)
    later = T0 + timedelta(days=1)
    if superseder == "cross-scope":  # a newer org item supersedes the narrower a
        newer = approved(
            store, scope=ORG, author=BOB, claim="Retention is 90 days.", valid_from=later
        )
    else:
        newer = approved(store, claim="Retention is 90 days.", valid_from=later)
    [r] = ingest(store, [_signed(store, newer)], actor="t", context=context)

    assert r.outcome is WriteOutcome.WRITTEN
    gone, survivor = _got(store, a.core.id), _got(store, b.core.id)
    assert (gone.status, gone.valid_to) == (Status.SUPERSEDED, later)
    closed = store.get_dispute(dispute.id)
    assert closed is not None and a.core.id not in closed.item_ids
    assert (closed.item_ids, closed.closed_at, closed.ruling_id) == ([b.core.id], clock.now, None)
    assert (survivor.status, survivor.valid_to) == (Status.ACTIVE, None)
    assert store.list_disputes() == []


def _fails_once(real: Any, before: Any = None) -> Any:
    """`real`, except that its first call raises StoreError (after calling `before`, if given)."""
    calls = 0

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            if before is not None:
                before()
            raise StoreError("the store went away")
        return real(*args, **kwargs)

    return wrapped


def test_a_failing_pair_act_leaves_no_half_written_candidate(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    cand = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8))
    context = _context(store, clock, label="supersedes")
    seen: list[Status] = []
    # The candidate supersedes the neighbour: update_state(SUPERSEDED), then link. The link
    # fails, by when the neighbour's state change is already written inside the batch.
    monkeypatch.setattr(
        store,
        "link",
        _fails_once(store.link, before=lambda: seen.append(_got(store, older.core.id).status)),
    )
    with pytest.raises(StoreError, match="went away"):
        ingest(store, [cand], actor="a", context=context)
    assert seen == [Status.SUPERSEDED]

    # The whole decision rolled back: the candidate still pending write, the neighbour as it was.
    [pending] = store.list_candidates("p1")
    assert pending.core.id == cand.core.id and pending.core.approval is not None
    assert pending.status is Status.CANDIDATE and pending.links == []
    o = _got(store, older.core.id)
    assert (o.status, o.valid_to, o.links) == (Status.ACTIVE, None, [])
    assert [e.action for e in store.query_audit(item_id=older.core.id)] == ["insert"]
    assert [e.action for e in store.query_audit(item_id=cand.core.id)] == [
        "put_candidate",
        "approve",
    ]

    # A retry once the failure clears lands the whole decision.
    results = ingest(store, [cand], actor="a", context=context)
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c, o = _got(store, cand.core.id), _got(store, older.core.id)
    assert (c.status, c.links) == (
        Status.ACTIVE,
        [Link(type=LinkType.SUPERSEDES, to_id=older.core.id)],
    )
    assert (o.status, o.valid_to) == (Status.SUPERSEDED, JUNE8)


@pytest.mark.parametrize(
    ("claim", "label"),
    [("deploys happen on TUESDAY", "unrelated"), ("Deploys happen every Tuesday.", "duplicate")],
    ids=["exact-duplicate", "classified-duplicate"],
)
def test_a_failing_discard_after_a_merge_leaves_no_merged_entry(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, claim: str, label: str
) -> None:
    # The exact duplicate merges in the first settle; the classified one mid-loop.
    target = _write_active(store, claim="Deploys happen on Tuesday.")
    cand = _signed(store, approved(store, claim=claim, author=BOB))
    assert (cand.content_hash == target.content_hash) is (label == "unrelated")
    context = _context(store, clock, label=label, extra={"p2": ["team:platform"]})
    monkeypatch.setattr(store, "discard_candidate", _fails_once(store.discard_candidate))
    with pytest.raises(StoreError, match="went away"):
        ingest(store, [cand], actor="p2", context=context)

    t = _got(store, target.core.id)
    assert (t.merged_sources, t.corroborated_by) == ([], [])
    assert [e.action for e in store.query_audit(item_id=target.core.id)] == ["insert"]
    [pending] = store.list_candidates("p2")
    assert pending.core.id == cand.core.id and pending.core.approval is not None
    assert pending.status is Status.CANDIDATE

    # A retry once the failure clears merges it exactly once.
    assert ingest(store, [cand], actor="p2", context=context) == [
        WriteResult(id=cand.core.id, outcome=WriteOutcome.MERGED, target_id=target.core.id)
    ]
    t = _got(store, target.core.id)
    assert [m.item_id for m in t.merged_sources] == [cand.core.id]
    assert [c.person_id for c in t.corroborated_by] == ["p2"]
    assert store.list_candidates("p2") == []


class _BatchProbe:
    """A classify completer that records, on each call, whether a store batch is open.

    Batches do not nest, so opening one succeeds exactly when none is open.
    """

    model_id = "batch-probe"

    def __init__(self, store: Store, label: str) -> None:
        self._store, self._label = store, label
        self.inside: list[bool] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        try:
            with self._store.batch():
                pass
        except StoreError:
            self.inside.append(True)
        else:
            self.inside.append(False)
        return Completion(data={"label": self._label}, usage=CALL)


@pytest.mark.parametrize("label", ["supersedes", "duplicate"])
def test_no_classify_call_runs_inside_a_batch(store: Store, clock: FakeClock, label: str) -> None:
    _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    _write_active(store, claim="Deploys need a green build.", valid_from=JUNE1)
    first = _signed(store, _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8))
    second = _signed(
        store, _approved_candidate(store, claim="Deploys on Monday.", valid_from=JUNE15)
    )
    probe = _BatchProbe(store, label)
    role = ClassifyRole(probe, TokenBudget("classify", None))
    ingest(store, [first, second], actor="a", context=_context(store, clock, classifier=role))
    assert probe.inside and not any(probe.inside)


# --- step 1: verify and authorise; the id pre-step; the retraction rule ----------------------


def test_an_unsigned_member_push_is_rejected_and_discarded(store: Store, clock: FakeClock) -> None:
    cand = approved(store)
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock))
    assert r.outcome is WriteOutcome.REJECTED and r.reason == "unsigned"
    assert store.get(cand.core.id, SOLO) is None
    assert _actions(store, cand.core.id)[-2:] == ["reject_unsigned", "discard_candidate"]
    [event] = [e for e in store.query_audit(item_id=cand.core.id) if e.action.startswith("reject")]
    assert (event.actor, event.on_behalf_of, event.time) == ("t", None, clock.now)

    # Half a signature is no signature. The row is gone now, and a push with no row has no
    # candidate to discard.
    clock.tick(minutes=1)
    half = _signed(store, cand).model_copy(update={"signer_key_id": None})
    [r] = ingest(store, [half], actor="t", context=_context(store, clock))
    assert (r.outcome, r.reason) == (WriteOutcome.REJECTED, "unsigned")
    assert _actions(store, cand.core.id)[-3:] == [
        "reject_unsigned",
        "discard_candidate",
        "reject_unsigned",
    ]
    assert store.query_audit(item_id=cand.core.id)[-1].time == clock.now


def test_a_revoked_key_is_rejected(store: Store, clock: FakeClock) -> None:  # Review Focus 2
    cand = _signed(store, approved(store))
    assert cand.signer_key_id is not None and cand.signature is not None
    key = store.get_key(cand.signer_key_id)
    assert key is not None and verify_core(cand.core, cand.signature, key.public_key)
    store.revoke_key(cand.signer_key_id, revoked_at=clock.now, actor="t")
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock))
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.REJECTED, reason="revoked_key")
    assert store.get(cand.core.id, SOLO) is None
    assert _actions(store, cand.core.id)[-2:] == ["reject_revoked_key", "discard_candidate"]


def test_a_key_of_another_person_or_a_bad_signature_is_rejected(
    store: Store, clock: FakeClock
) -> None:
    alice_key, alice = _enrolled(store, "p1")
    bob_key, bob = _enrolled(store, "p2")
    # Alice approves each of these; each signature fails a different check.
    by_bob = approved(store, claim="Deploys need two reviewers.")
    [by_bob] = sign_items([by_bob], bob_key, bob)  # a sound signature, by the wrong person
    forged = approved(store, claim="Deploys need a change ticket.")
    forged = forged.model_copy(
        update={"signature": sign_core(forged.core, bob_key), "signer_key_id": alice.key_id}
    )
    tampered = _signed(store, approved(store, claim="Deploys need a green build."))
    tampered = tampered.model_copy(
        update={"core": tampered.core.model_copy(update={"topics": ["changed"]})}
    )
    for item, reason in (
        (by_bob, "approver_not_key_person"),
        (forged, "bad_signature"),
        (tampered, "bad_signature"),
    ):
        [r] = ingest(store, [item], actor="t", context=_context(store, clock))
        assert r == WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason=reason)
        assert store.get(item.core.id, SOLO) is None
        assert _actions(store, item.core.id)[-2:] == [f"reject_{reason}", "discard_candidate"]
        assert store.find_by_content_hash(item.content_hash, "team:platform") == []


def test_a_push_signed_by_an_unenrolled_key_is_rejected(store: Store, clock: FakeClock) -> None:
    cand = _signed(store, approved(store)).model_copy(update={"signer_key_id": "0" * 16})
    assert store.get_key("0" * 16) is None  # no KeyRecord has that id
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock))
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.REJECTED, reason="unknown_key")
    assert store.get(cand.core.id, SOLO) is None
    assert _actions(store, cand.core.id)[-2:] == ["reject_unknown_key", "discard_candidate"]


def test_a_resent_id_with_different_signed_fields_is_an_id_conflict(
    store: Store, clock: FakeClock
) -> None:
    cand = _signed(store, approved(store))
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock))
    assert r.outcome is WriteOutcome.WRITTEN
    live = _got(store, cand.core.id)
    before = _actions(store, cand.core.id)
    copy = cand.model_copy(update={"core": cand.core.model_copy(update={"topics": ["changed"]})})
    [r] = ingest(store, [copy], actor="t", context=_context(store, clock))
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.REJECTED, reason="id_conflict")
    # The live row is no candidate, so nothing is discarded and it stays as it was.
    assert _got(store, cand.core.id) == live
    assert _actions(store, cand.core.id) == [*before, "reject_id_conflict"]
    # The same signed fields again are a no-op, and no step runs: not even the signature check.
    unsigned = cand.model_copy(update={"signature": None, "signer_key_id": None})
    [r] = ingest(store, [unsigned], actor="t", context=_context(store, clock))
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.NOOP)
    assert _actions(store, cand.core.id) == [*before, "reject_id_conflict"]


_OTHER_SHAPES: dict[str, Callable[[], str]] = {
    "lower": lambda: new_item_id().lower(),
    "not_crockford": lambda: "U" + new_item_id()[1:],
    "ansi": lambda: "\x1b[2J\x1b[31mFAKE" + "A" * 13,
}


def _assert_rejected_for_its_shape(
    store: Store, bad: str, result: WriteResult, *, before: int, role: ClassifyRole
) -> None:
    """The id_shape result, the candidate row discarded, one reject audit naming no item, and
    no classify call."""
    assert result == WriteResult(id=bad, outcome=WriteOutcome.REJECTED, reason="id_shape")
    assert store.get(bad, INGEST_READER) is None
    rejects = [
        (event.action, event.item_id, event.actor)
        for event in store.query_audit()[before:]
        if event.action.startswith("reject_")
    ]
    assert rejects == [("reject_id_shape", None, "p1")]
    assert role.budget.spent == 0


@pytest.mark.parametrize("shape", sorted(_OTHER_SHAPES))
def test_an_id_of_another_shape_is_rejected_before_any_step(
    store: Store, clock: FakeClock, shape: str
) -> None:
    # The push route refuses such an id as `id_shape`; ingest refuses it too, for an item that
    # reaches it another way. A server-side approval would otherwise be written.
    bad = _OTHER_SHAPES[shape]()
    item = approved(store, id=bad, claim="Deploys happen on Tuesday.")
    role = _scripted("unrelated")
    before = len(store.query_audit())

    [result] = ingest(
        store, [item], actor="p1", context=_context(store, clock, classifier=role, server_side=True)
    )

    _assert_rejected_for_its_shape(store, bad, result, before=before, role=role)


def test_a_question_with_an_id_of_another_shape_is_rejected_too(
    store: Store, clock: FakeClock
) -> None:
    bad = new_item_id().lower()
    question = make_question(item_id=bad, approved=False)
    assert is_kb_ask(question) and question.core.question is not None
    assert question.core.question.asked_by == "p1"
    store.put_candidate(question)
    item = store.approve(bad, "p1")
    role = _scripted("unrelated")
    before = len(store.query_audit())

    [result] = ingest(
        store, [item], actor="p1", context=_context(store, clock, classifier=role, server_side=True)
    )

    _assert_rejected_for_its_shape(store, bad, result, before=before, role=role)


def test_an_approver_who_cannot_read_the_scope_now_is_rejected_whatever_approved_at_says(
    store: Store, clock: FakeClock
) -> None:
    # Bob signs his own approvals of team:platform items, a scope he does not read now. The
    # signed approved_at, recent or long past, is never consulted.
    clock.tick(days=30)
    pushes = [
        _signed(
            store,
            make_item(
                Status.CANDIDATE,
                claim=claim,
                author=BOB,
                approval=Approval(approver="p2", approved_at=when),
            ),
        )
        for claim, when in (
            ("Deploys need two reviewers.", clock.now),
            ("Deploys need a change ticket.", T0 - timedelta(days=365)),
        )
    ]
    for push in pushes:
        [r] = ingest(store, [push], actor="t", context=_context(store, clock))
        assert (r.outcome, r.reason) == (WriteOutcome.REJECTED, "approver_cannot_read_scope")
        # Pushed without a candidate row: audited, and there is nothing to discard.
        assert _actions(store, push.core.id) == ["reject_approver_cannot_read_scope"]
    # Once Bob reads the scope, the same pushes are written, approved_at as it was.
    granted = _context(store, clock, extra={"p2": ["team:platform"]})
    assert [r.outcome for r in ingest(store, pushes, actor="t", context=granted)] == [
        WriteOutcome.WRITTEN,
        WriteOutcome.WRITTEN,
    ]


def test_a_server_side_approval_needs_no_signature(store: Store, clock: FakeClock) -> None:
    cand = approved(store)
    server = _context(store, clock, server_side=True)
    assert ingest(store, [cand], actor="t", context=server) == [
        WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)
    ]
    got = _got(store, cand.core.id)
    assert (got.status, got.signature, got.signer_key_id) == (Status.ACTIVE, None, None)
    # The approver must still read the scope now.
    other = approved(store, claim="Releases freeze on Friday.", author=BOB)
    [r] = ingest(store, [other], actor="t", context=server)
    assert (r.outcome, r.reason) == (WriteOutcome.REJECTED, "approver_cannot_read_scope")
    assert store.get(other.core.id, SOLO) is None


def _captured(store: Store, offsets: Sequence[timedelta], base: datetime) -> Item:
    """Alice's approved candidate whose sources were captured at `base` plus each offset."""
    sources = [
        Source(type="session", link=f"session://{n}", excerpt="deploys", captured_at=base + delta)
        for n, delta in enumerate(offsets)
    ]
    return _signed(store, approved(store, sources=sources))


@pytest.mark.parametrize(
    ("kind", "offsets", "outcome"),
    [
        (TombstoneKind.RETRACTION, [timedelta(hours=-1)], WriteOutcome.BLOCKED),
        (TombstoneKind.RETRACTION, [timedelta(0)], WriteOutcome.WRITTEN),
        (TombstoneKind.RETRACTION, [timedelta(hours=1)], WriteOutcome.WRITTEN),
        (TombstoneKind.RETRACTION, [timedelta(hours=-1), timedelta(hours=1)], WriteOutcome.WRITTEN),
        (TombstoneKind.FORGET, [timedelta(hours=1)], WriteOutcome.BLOCKED),
    ],
    ids=["earlier", "at-the-time", "later", "one-source-later", "forget-blocks-later"],
)
def test_a_retraction_tombstone_blocks_only_copies_captured_before_it(
    store: Store,
    clock: FakeClock,
    kind: TombstoneKind,
    offsets: list[timedelta],
    outcome: WriteOutcome,
) -> None:
    cand = _captured(store, offsets, clock.now)
    secret = store.get_meta().secret
    stone = store.put_tombstone(
        new_item_id(), keyed_hash(secret, cand.content_hash, "person:p1"), kind
    )
    assert stone.time == clock.now
    blocked = outcome is WriteOutcome.BLOCKED
    assert tombstoned(store, cand) is blocked
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock))
    assert r.outcome is outcome
    if blocked:
        assert r.reason == "tombstone" and store.get(cand.core.id, SOLO) is None
        assert _actions(store, cand.core.id)[-2:] == ["reject_tombstone", "discard_candidate"]
    else:
        assert _got(store, cand.core.id).status is Status.ACTIVE


def test_an_everyone_tombstone_blocks_every_author(store: Store, clock: FakeClock) -> None:
    claim = "Releases freeze on Friday."
    by_alice = _signed(store, approved(store, claim=claim))
    by_bob = _signed(store, approved(store, claim=claim, author=BOB))
    assert by_alice.content_hash == by_bob.content_hash
    secret = store.get_meta().secret
    # Only the author-free key: no author key of either matches.
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, by_alice.content_hash, None), TombstoneKind.FORGET
    )
    context = _context(store, clock, extra={"p2": ["team:platform"]})
    assert ingest(store, [by_alice, by_bob], actor="t", context=context) == [
        WriteResult(id=by_alice.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone"),
        WriteResult(id=by_bob.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone"),
    ]
    for item in (by_alice, by_bob):
        assert store.get(item.core.id, SOLO) is None
        assert _actions(store, item.core.id)[-2:] == ["reject_tombstone", "discard_candidate"]
    assert store.find_by_content_hash(by_alice.content_hash, "team:platform") == []


@pytest.mark.parametrize(
    ("claim", "label"),
    [("deploys happen on TUESDAY", "unrelated"), ("Deploys happen every Tuesday.", "duplicate")],
    ids=["exact-duplicate", "classified-duplicate"],
)
def test_a_signed_duplicate_merges_with_its_signer_key_recorded(
    store: Store, clock: FakeClock, claim: str, label: str
) -> None:
    live = _write_active(store, scope=ACME)  # by Alice
    cand = _signed(store, approved(store, claim=claim, scope=ACME, author=BOB))
    key_id = cand.signer_key_id
    assert key_id is not None
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock, label=label))
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.MERGED, target_id=live.core.id)
    target = _got(store, live.core.id)
    assert len(target.merged_sources) == len(target.corroborated_by) == 1
    assert store.merged_entries_by_key(key_id) == [
        (live.core.id, m.entry_id) for m in target.merged_sources
    ] + [(live.core.id, c.entry_id) for c in target.corroborated_by]
    assert all(m.signer_key_id == key_id for m in target.merged_sources)
    assert all(c.signer_key_id == key_id for c in target.corroborated_by)


@pytest.mark.parametrize(
    ("claim", "label"),
    [("deploys happen on TUESDAY", "unrelated"), ("Deploys happen every Tuesday.", "duplicate")],
    ids=["exact-duplicate", "classified-duplicate"],
)
def test_an_exact_duplicate_without_a_candidate_row_merges(
    store: Store, clock: FakeClock, claim: str, label: str
) -> None:
    live = _write_active(store, scope=ACME)  # by Alice
    # Bob's copy as a member push carries it: approved and signed on his own machine, so this
    # store holds no candidate row for it.
    unapproved = make_item(Status.CANDIDATE, claim=claim, scope=ACME, author=BOB)
    core = unapproved.core.model_copy(
        update={"approval": Approval(approver="p2", approved_at=clock.now)}
    )
    pushed = _signed(store, unapproved.model_copy(update={"core": core}))
    assert store.get(pushed.core.id, SOLO) is None
    [r] = ingest(store, [pushed], actor="p2", context=_context(store, clock, label=label))
    assert r == WriteResult(id=pushed.core.id, outcome=WriteOutcome.MERGED, target_id=live.core.id)
    target = _got(store, live.core.id)
    assert [m.item_id for m in target.merged_sources] == [pushed.core.id]
    assert [c.person_id for c in target.corroborated_by] == ["p2"]
    assert store.get(pushed.core.id, SOLO) is None
    assert "discard_candidate" not in [event.action for event in store.query_audit()]


def test_a_resent_merged_id_is_a_noop_naming_its_target(store: Store, clock: FakeClock) -> None:
    live = _write_active(store, scope=ACME)
    candidate = make_item(Status.CANDIDATE, scope=ACME, author=BOB)
    store.put_candidate(candidate)
    first = _signed(store, store.approve(candidate.core.id, "p2"))
    [r] = ingest(store, [first], actor="t", context=_context(store, clock))
    assert r.outcome is WriteOutcome.MERGED
    merged = _got(store, live.core.id)

    # The same id queued, approved and signed again is a no-op naming the item it merged into.
    store.put_candidate(candidate)
    again = _signed(store, store.approve(candidate.core.id, "p2"))
    noop = WriteResult(id=candidate.core.id, outcome=WriteOutcome.NOOP, target_id=live.core.id)
    assert ingest(store, [again], actor="t", context=_context(store, clock)) == [noop]
    assert _got(store, live.core.id) == merged  # no new merged entry or corroboration
    assert store.get(candidate.core.id, SOLO) is None  # its candidate row is discarded
    assert _actions(store, candidate.core.id)[-1] == "discard_candidate"
    # Pushed again without a row, it is the same no-op, with nothing to discard.
    count = len(_actions(store, candidate.core.id))
    assert ingest(store, [again], actor="t", context=_context(store, clock)) == [noop]
    assert len(_actions(store, candidate.core.id)) == count
    assert not any(a.startswith("reject_") for a in _actions(store, candidate.core.id))


class _ForgetsWhileClassifying:
    """A classify completer that tombstones the candidate's claim before it answers, as a
    `kb forget` running in another process would, while the pairs are classified."""

    model_id = "forgets-while-classifying"

    def __init__(self, store: Store, item: Item) -> None:
        self._store, self._item = store, item

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        secret = self._store.get_meta().secret
        stone = keyed_hash(secret, self._item.content_hash, "person:p1")
        self._store.put_tombstone(new_item_id(), stone, TombstoneKind.FORGET)
        return Completion(data={"label": "unrelated"}, usage=CALL)


@pytest.mark.parametrize("case", ["unsigned", "tombstone", "tombstone-while-classifying"])
def test_a_rejections_audit_and_discard_land_together_or_not_at_all(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # The audit and the discard share the batch that decided the rejection: step 1 and the
    # first settle's, or the write batch's second settle.
    context = _context(store, clock)
    if case == "unsigned":
        item, reason = approved(store), "unsigned"
    elif case == "tombstone":
        item, reason = _signed(store, approved(store)), "tombstone"
        secret = store.get_meta().secret
        stone = keyed_hash(secret, item.content_hash, "person:p1")
        store.put_tombstone(new_item_id(), stone, TombstoneKind.FORGET)
    else:
        # Forgotten while the pairs are classified: the write batch's second settle sees it.
        _write_active(store, claim="Deploys need a green build.")
        item, reason = _signed(store, approved(store)), "tombstone"
        role = ClassifyRole(_ForgetsWhileClassifying(store, item), TokenBudget("classify", None))
        context = _context(store, clock, classifier=role)
    action = f"reject_{reason}"

    # The discard fails, so its batch rolls back the audit with it: neither lands.
    monkeypatch.setattr(store, "discard_candidate", _fails_once(store.discard_candidate))
    with pytest.raises(StoreError, match="went away"):
        ingest(store, [item], actor="t", context=context)
    assert action not in _actions(store, item.core.id)
    [pending] = store.list_candidates("p1")
    assert pending.core.id == item.core.id and pending.core.approval is not None

    # A retry once the failure clears lands both, the audit exactly once.
    [r] = ingest(store, [item], actor="t", context=context)
    assert (r.outcome, r.reason) == (
        WriteOutcome.BLOCKED if reason == "tombstone" else WriteOutcome.REJECTED,
        reason,
    )
    assert _actions(store, item.core.id).count(action) == 1
    assert _actions(store, item.core.id)[-2:] == [action, "discard_candidate"]
    assert store.get(item.core.id, SOLO) is None


# --- the cross-scope shortlist and the act table's second column -----------------------------

ORG = ACME  # wider than team:platform and than every member's person scope
DAVE = Person(person_id="p4", display_name="dave")  # in no team and no org


class _SeesExisting:
    """A classify completer that records each existing claim it is shown, and answers
    unrelated to every pair."""

    model_id = "sees-existing"

    def __init__(self) -> None:
        self.existing: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.existing.append(json.loads(data_payload(prompt))["existing"]["claim"])
        return Completion(data={"label": "unrelated"}, usage=CALL)


def _by_claim(labels: Mapping[str, str]) -> ClassifyRole:
    return ClassifyRole(_ByExistingClaim(dict(labels)), TokenBudget("classify", None))


def _chain(store: Store, item_id: str, reader: Reader) -> list[tuple[str, str]]:
    return [(e.kind, e.item_id) for e in store.history(item_id, reader) if e.kind != "audit"]


def test_shortlist_covers_wider_and_narrower_never_unrelated(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = _write_active(store, claim="Deploys happen on Tuesdays.")
    wider = _write_active(
        store, scope=ORG, author=BOB, claim="Deploys happen on Tuesday, org wide."
    )
    narrower = _write_active(
        store, scope=Scope(kind="person", id="p1"), claim="Deploys happen on Tuesday for me."
    )
    unrelated = _write_active(
        store,
        scope=Scope(kind="team", id="finance"),
        author=BOB,
        claim="Deploys happen on Tuesday in finance.",
    )
    asked: list[list[str]] = []
    real = store.neighbours

    def recorded(item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        asked.append(list(scopes))
        return real(item, k, scopes)

    monkeypatch.setattr(store, "neighbours", recorded)
    seen = _SeesExisting()
    role = ClassifyRole(seen, TokenBudget("classify", None))
    cand = _signed(store, approved(store, claim="Deploys happen on Tuesday."))
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock, classifier=role))

    assert r.outcome is WriteOutcome.WRITTEN
    # Its own scope, then the wider org, then the narrower person scope of its one member.
    assert asked == [["team:platform", "org:acme", "person:p1"]]
    assert sorted(seen.existing) == sorted(i.core.claim for i in (own, wider, narrower))
    assert unrelated.core.claim not in seen.existing


@pytest.mark.parametrize(
    "label", ["contradicts", "supersedes", "refines", "different_context", "duplicate"]
)
def test_cross_scope_never_changes_the_wider_item(
    store: Store, clock: FakeClock, label: str
) -> None:  # Review Focus 3; a fresh store per label
    org = _write_active(store, scope=ORG, author=BOB, claim="Retention is 90 days.")
    before = store.get(org.core.id, SOLO)
    cand = approved(
        store, claim=f"Retention is 30 days, {label}.", valid_from=T0 + timedelta(days=1)
    )
    [r] = ingest(
        store, [_signed(store, cand)], actor="t", context=_context(store, clock, label=label)
    )
    assert store.get(org.core.id, SOLO) == before and r.outcome is WriteOutcome.WRITTEN
    assert _actions(store, org.core.id) == ["insert"]  # no event names the wider item
    got = _got(store, cand.core.id)  # the cross-scope branch ran on the narrower item
    links = {
        "duplicate": LinkType.DUPLICATE_OF,
        "refines": LinkType.REFINES,
        "different_context": LinkType.RELATED,
    }
    if label in links:
        assert got.status is Status.ACTIVE and got.flags == []
        assert [(link.type, link.to_id) for link in got.links] == [(links[label], org.core.id)]
    else:
        assert got.status is Status.ACTIVE and got.flags == ["wider_conflict"] and got.links == []


def test_narrower_newer_contradiction_flags_wider_conflict_and_notifies_its_author(
    store: Store, clock: FakeClock
) -> None:
    org = _write_active(store, scope=ORG, author=BOB, claim="Retention is 90 days.")
    cand = _signed(
        store, approved(store, claim="Retention is 30 days.", valid_from=T0 + timedelta(days=1))
    )
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock, label="contradicts"))

    assert r.outcome is WriteOutcome.WRITTEN
    got = _got(store, cand.core.id)
    assert (got.status, got.flags, got.links) == (Status.ACTIVE, ["wider_conflict"], [])
    assert _got(store, org.core.id).flags == [] and store.list_disputes() == []
    [notice] = store.list_notices("p1")
    source = cand.core.sources[0]
    assert (notice.kind, notice.recipient, notice.item_id) == (
        NoticeKind.WIDER_CONFLICT,
        "p1",
        cand.core.id,
    )
    assert (notice.source_link, notice.excerpt, notice.captured_at) == (
        source.link,
        source.excerpt,
        source.captured_at,
    )
    assert (notice.created_at, notice.dismissed_at) == (clock.now, None)
    assert store.list_notices("p2") == []

    # A second wider item the narrower one contradicts adds no notice while that one is open.
    clock.tick(hours=1)
    again = _signed(store, approved(store, scope=ORG, author=BOB, claim="Retention is 120 days."))
    labels = {cand.core.claim: "contradicts", org.core.claim: "unrelated"}
    context = _context(store, clock, classifier=_by_claim(labels))
    [r] = ingest(store, [again], actor="t", context=context)
    assert r.outcome is WriteOutcome.WRITTEN
    assert _got(store, cand.core.id).flags == ["wider_conflict"]  # once only
    assert store.list_notices("p1") == [notice]

    # Once it is dismissed, the next conflict asks again.
    store.dismiss_notice(notice.id, dismissed_at=clock.now, actor="p1")
    clock.tick(hours=1)
    third = _signed(store, approved(store, scope=ORG, author=BOB, claim="Retention is 365 days."))
    labels[again.core.claim] = "unrelated"
    context = _context(store, clock, classifier=_by_claim(labels))
    [r] = ingest(store, [third], actor="t", context=context)
    assert r.outcome is WriteOutcome.WRITTEN
    [fresh] = store.list_notices("p1")
    assert fresh.id != notice.id and (fresh.item_id, fresh.created_at) == (cand.core.id, clock.now)
    assert fresh.kind is NoticeKind.WIDER_CONFLICT


def test_no_wider_conflict_notice_for_an_author_who_cannot_read_the_scope(
    store: Store, clock: FakeClock
) -> None:
    team = _write_active(
        store, author=Author(person_id="p4", display_name="dave", harvester_id="h4")
    )
    cand = _signed(store, approved(store, scope=ORG, author=BOB, valid_from=T0 + timedelta(days=1)))
    context = dataclasses.replace(
        _context(store, clock, label="contradicts"),
        graph=ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, DAVE]),
    )
    [r] = ingest(store, [cand], actor="t", context=context)

    assert r.outcome is WriteOutcome.WRITTEN
    assert _got(store, team.core.id).flags == ["wider_conflict"]
    assert store.list_notices("p4", include_dismissed=True) == []
    assert store.list_notices("p1") == store.list_notices("p2") == []
    got = _got(store, cand.core.id)  # the wider candidate is written as it came
    assert (got.status, got.flags, got.links) == (Status.ACTIVE, [], [])


def test_a_question_with_the_same_text_is_never_a_merge_target(
    store: Store, clock: FakeClock
) -> None:
    # A question is never a merge target (spec Ingest), even with the very claim a fact states.
    question = make_question("Deploys happen on Tuesday.", status=Status.ACTIVE)
    store.insert([question], actor="ingest")
    fact = _signed(store, approved(store))
    assert fact.content_hash == question.content_hash

    [r] = ingest(store, [fact], actor="t", context=_context(store, clock))

    assert r == WriteResult(id=fact.core.id, outcome=WriteOutcome.WRITTEN)
    assert _got(store, question.core.id).merged_sources == []
    holders = knowledge_holders(store, fact.content_hash, "team:platform")
    assert [held.core.id for held in holders] == [fact.core.id]


def test_a_kb_ask_item_is_a_question_with_the_kb_ask_marker() -> None:
    assert is_kb_ask(make_question())
    # Before M4a `[solo] harvester_id = "kb-ask"` was allowed, so the marker alone names a
    # harvested fact candidate, never a question.
    marked = Author(person_id="p1", display_name="Alice", harvester_id=KB_ASK_HARVESTER_ID)
    assert not is_kb_ask(make_item(Status.CANDIDATE, author=marked))
    asked_elsewhere = make_question().core.model_copy(update={"author": ALICE})
    assert not is_kb_ask(Item(core=asked_elsewhere, status=Status.CANDIDATE))


def test_the_shared_propose_helper_appends_and_audits_without_a_notice(
    store: Store, clock: FakeClock
) -> None:
    made = T0 - timedelta(days=20)
    question = make_question(
        status=Status.ACTIVE,
        item_id=str(ULID.from_datetime(made)),
        question_state=QuestionState(assigned_expert="p3"),
    )
    store.insert([question], actor="ingest")
    first, second = _write_active(store), _write_active(store, claim="Retention is 90 days.")

    propose(store, question.core.id, first.core.id, now=clock.now)
    stored = propose(store, question.core.id, second.core.id, now=clock.now, actor="p9")

    assert ULID.from_str(question.core.id).datetime == made
    assert stored.question_state == QuestionState(
        assigned_expert="p3", proposed_answers=[first.core.id, second.core.id]
    )
    proposals = [
        (event.related_id, event.actor, event.time)
        for event in store.query_audit(item_id=question.core.id)
        if event.action == "propose_answer"
    ]
    assert proposals == [(first.core.id, "test", clock.now), (second.core.id, "p9", clock.now)]
    assert store.notices_for(question.core.id) == []


def test_post_notice_is_the_one_reader_guard(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, NoticeKind, bool]] = []

    def recording(
        store: Store, notice: Notice, *, graph: ScopeGraph, scope: str, actor: str
    ) -> bool:
        written = post_notice(store, notice, graph=graph, scope=scope, actor=actor)
        calls.append((notice.recipient, notice.kind, written))
        return written

    # notify_wider_conflict lives in ingest_context and imports post_notice there
    monkeypatch.setattr("hivewise_core.ingest_context.post_notice", recording)
    context = dataclasses.replace(
        _context(store, clock, label="contradicts"),
        graph=ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, DAVE]),
    )
    # Dave reads no team: ingest hands his notice to the guard, which writes nothing.
    team = _write_active(
        store, author=Author(person_id="p4", display_name="dave", harvester_id="h4")
    )
    cand = _signed(store, approved(store, scope=ORG, author=BOB, valid_from=T0 + timedelta(days=1)))
    [r] = ingest(store, [cand], actor="t", context=context)

    assert r.outcome is WriteOutcome.WRITTEN
    assert _got(store, team.core.id).flags == ["wider_conflict"]
    assert calls == [("p4", NoticeKind.WIDER_CONFLICT, False)]
    assert store.list_notices("p4", include_dismissed=True) == []

    # The positive control: Alice reads her own team item, so the guard writes her notice.
    calls.clear()
    org = _write_active(store, scope=ORG, author=BOB, claim="Retention is 90 days.")
    mine = _signed(
        store, approved(store, claim="Retention is 30 days.", valid_from=T0 + timedelta(days=2))
    )
    labels = {org.core.claim: "contradicts", team.core.claim: "unrelated"}
    context = dataclasses.replace(context, classifier=_by_claim(labels))
    [r] = ingest(store, [mine], actor="t", context=context)

    assert r.outcome is WriteOutcome.WRITTEN
    assert calls == [("p1", NoticeKind.WIDER_CONFLICT, True)]
    [notice] = store.list_notices("p1")
    assert (notice.kind, notice.item_id) == (NoticeKind.WIDER_CONFLICT, mine.core.id)


@pytest.mark.parametrize("candidate", ["narrower", "wider"])
def test_wider_newer_supersedes_the_narrower(
    store: Store, clock: FakeClock, candidate: str
) -> None:
    later = T0 + timedelta(days=1)
    context = _context(store, clock, label="supersedes")
    if candidate == "narrower":
        # A late-arriving narrower item is written already superseded by the newer wider one.
        wider = _write_active(
            store, scope=ORG, author=BOB, claim="Retention is 90 days.", valid_from=later
        )
        before = store.get(wider.core.id, SOLO)
        narrower = _signed(store, approved(store, claim="Retention is 30 days."))
        [r] = ingest(store, [narrower], actor="t", context=context)
        assert store.get(wider.core.id, SOLO) == before
        assert _actions(store, wider.core.id) == ["insert"]
    else:
        narrower = _write_active(store, claim="Retention is 30 days.")
        wider = _signed(
            store,
            approved(store, scope=ORG, author=BOB, claim="Retention is 90 days.", valid_from=later),
        )
        [r] = ingest(store, [wider], actor="t", context=context)
        audit = [(e.action, e.item_id) for e in store.query_audit()]
        assert ("supersede", narrower.core.id) in audit
        w = _got(store, wider.core.id)  # written live, and nothing is written to it after
        assert (w.status, w.valid_to, w.links, w.flags) == (Status.ACTIVE, None, [], [])
        assert _actions(store, wider.core.id) == ["put_candidate", "approve", "insert"]

    assert r.outcome is WriteOutcome.WRITTEN
    n = _got(store, narrower.core.id)
    assert (n.status, n.valid_to, n.flags) == (Status.SUPERSEDED, later, [])
    assert n.links == [Link(type=LinkType.SUPERSEDED_BY, to_id=wider.core.id)]
    assert store.list_notices("p1") == store.list_notices("p2") == []
    assert _chain(store, narrower.core.id, SOLO) == [("superseded_by", wider.core.id)]
    both = Reader(person_id="p1", scopes=frozenset({"team:platform", "org:acme"}))
    assert _chain(store, wider.core.id, both) == [("supersedes", narrower.core.id)]
    org_only = Reader(person_id="p9", scopes=frozenset({"org:acme"}))
    assert _chain(store, wider.core.id, org_only) == []


@pytest.mark.parametrize("offset", [timedelta(days=1), timedelta(0)], ids=["newer", "tied"])
def test_wider_candidate_is_written_live_and_a_newer_narrower_neighbour_is_flagged(
    store: Store, clock: FakeClock, offset: timedelta
) -> None:
    # A tie counts as the narrower being newer: it is flagged, never superseded.
    team = _write_active(store, claim="Retention is 30 days.", valid_from=T0 + offset)
    cand = _signed(store, approved(store, scope=ORG, author=BOB, claim="Retention is 90 days."))
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock, label="supersedes"))

    assert r.outcome is WriteOutcome.WRITTEN
    c, t = _got(store, cand.core.id), _got(store, team.core.id)
    assert (c.status, c.valid_to, c.flags, c.links) == (Status.ACTIVE, None, [], [])
    assert (t.status, t.valid_to, t.flags, t.links) == (
        Status.ACTIVE,
        None,
        ["wider_conflict"],
        [],
    )
    [notice] = store.list_notices("p1")
    assert (notice.kind, notice.item_id) == (NoticeKind.WIDER_CONFLICT, team.core.id)
    assert store.list_notices("p2") == []
    assert not any(e.action == "supersede" for e in store.query_audit())


@pytest.mark.parametrize("candidate", ["narrower", "wider"])
def test_cross_scope_duplicate_links_narrower_duplicate_of_wider_and_search_shows_the_wider(
    store: Store, clock: FakeClock, candidate: str
) -> None:
    claim = "Deploys happen on Tuesday."
    sibling_claim = "Deploys need a green build on Tuesday."
    # A sibling in the candidate's own scope: a cross-scope duplicate is not terminal, so the
    # sibling's pair is still classified and acted on.
    if candidate == "narrower":
        wider = _write_active(store, scope=ORG, author=BOB, claim=claim)
        sibling = _write_active(store, claim=sibling_claim)
        cand = _signed(store, approved(store, claim=claim))
        narrower_id, wider_id = cand.core.id, wider.core.id
    else:
        narrower = _write_active(store, claim=claim)
        sibling = _write_active(store, scope=ORG, author=BOB, claim=sibling_claim)
        cand = _signed(store, approved(store, scope=ORG, author=BOB, claim=claim))
        narrower_id, wider_id = narrower.core.id, cand.core.id
    labels = {claim: "duplicate", sibling_claim: "refines"}
    context = _context(store, clock, classifier=_by_claim(labels))
    [r] = ingest(store, [cand], actor="t", context=context)

    # Both are kept: nothing merges across scopes.
    assert r == WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)
    n, w = _got(store, narrower_id), _got(store, wider_id)
    assert (n.status, w.status) == (Status.ACTIVE, Status.ACTIVE)
    assert n.merged_sources == w.merged_sources == []
    pair = [(link.type, link.to_id) for link in n.links if link.to_id == wider_id]
    assert pair == [(LinkType.DUPLICATE_OF, wider_id)]
    assert not any(link.to_id == narrower_id for link in w.links)
    assert Link(type=LinkType.REFINES, to_id=sibling.core.id) in _got(store, cand.core.id).links
    # Retrieval shows the wider one, to every reader of both.
    for reader in (PLATFORM, SOLO):
        found = [c.id for c in kb_search(store, reader=reader, query=claim) if c.claim == claim]
        assert found == [wider_id]


def test_a_wider_candidate_that_refines_links_refined_by_on_the_narrower_item(
    store: Store, clock: FakeClock
) -> None:
    team = _write_active(store, claim="Retention is 30 days for platform logs.")
    cand = _signed(store, approved(store, scope=ORG, author=BOB, claim="Retention is 30 days."))
    [r] = ingest(store, [cand], actor="t", context=_context(store, clock, label="refines"))

    assert r.outcome is WriteOutcome.WRITTEN
    c, t = _got(store, cand.core.id), _got(store, team.core.id)
    assert (c.status, c.links, c.flags) == (Status.ACTIVE, [], [])
    assert [(link.type, link.to_id) for link in t.links] == [(LinkType.REFINED_BY, cand.core.id)]
    assert (t.status, t.flags) == (Status.ACTIVE, [])
    # history() reads the supersede chain only, never refines or refined_by.
    assert _chain(store, team.core.id, SOLO) == _chain(store, cand.core.id, SOLO) == []


def _sources_of(source_type: str) -> list[Source]:
    return [Source(type=source_type, link="kb://add", excerpt="deploys", captured_at=T0)]


def test_written_items_start_at_source_authority_trust(store: Store, clock: FakeClock) -> None:
    claims = {
        "manual": "Deploys need a green build.",
        "session": "Deploys run on Tuesday.",
        "carrier-pigeon": "Deploys freeze in December.",
    }
    items = [
        _signed(store, approved(store, claim=claim, sources=_sources_of(source_type)))
        for source_type, claim in claims.items()
    ]
    results = ingest(store, items, actor="t", context=_context(store, clock))
    assert [r.outcome for r in results] == [WriteOutcome.WRITTEN] * 3
    # A manual source starts at 0.6, a session at 0.5, and a type with no authority at 0.5.
    assert [_got(store, i.core.id).trust for i in items] == [0.6, 0.5, 0.5]

    # The context's authorities, as kb.toml sets them.
    meeting = _signed(
        store, approved(store, claim="Deploys need two reviewers.", sources=_sources_of("meeting"))
    )
    custom = dataclasses.replace(
        _context(store, clock), source_authority={**DEFAULT_SOURCE_AUTHORITY, "meeting": 0.95}
    )
    ingest(store, [meeting], actor="t", context=custom)
    assert _got(store, meeting.core.id).trust == 0.95
    # write_approved, which only tests call, keeps the item's own 0.5.
    plain = approved(store, claim="Deploys page the on-call.", sources=_sources_of("manual"))
    write_approved(store, [plain], actor="t")
    assert _got(store, plain.core.id).trust == 0.5


@pytest.mark.parametrize(
    ("claim", "label"),
    [("deploys happen on TUESDAY", "unrelated"), ("Deploys happen every Tuesday.", "duplicate")],
    ids=["exact-duplicate", "classified-duplicate"],
)
def test_an_exact_duplicate_merge_recomputes_trust_under_the_configured_authority(
    store: Store, clock: FakeClock, claim: str, label: str
) -> None:
    # The exact duplicate merges through _settle, the classified one in the classify loop.
    live = _write_active(store, scope=ACME)  # by Alice, from the factory's "session" source
    duplicate = _signed(store, approved(store, claim=claim, scope=ACME, author=BOB))
    context = dataclasses.replace(
        _context(store, clock, label=label),
        source_authority={**DEFAULT_SOURCE_AUTHORITY, "session": 0.7},
    )
    [result] = ingest(store, [duplicate], actor="t", context=context)
    assert result == WriteResult(
        id=duplicate.core.id, outcome=WriteOutcome.MERGED, target_id=live.core.id
    )
    assert _got(store, live.core.id).trust == 0.8  # 0.7 and one corroborator


def test_a_merge_recomputes_trust_with_the_targets_votes(store: Store) -> None:
    # write_approved keeps the default authorities, and the target's votes still count.
    live = _write_active(store, scope=ACME)
    store.record_vote(
        live.core.id, Principal(id="p3", person_id="p3", kind="human"), "wrong", actor="t"
    )
    duplicate = approved(store, claim="deploys happen on TUESDAY", scope=ACME, author=BOB)
    [result] = write_approved(store, [duplicate], actor="t")
    assert result.outcome is WriteOutcome.MERGED
    assert _got(store, live.core.id).trust == 0.45  # 0.5 + 0.1 - 0.15


# --- superseding a contested item, and the re-check -------------------------------------------


@pytest.mark.parametrize("neighbour_scope", ["same", "narrower"])
def test_ingest_superseding_a_contested_neighbour_dismisses_its_contested_notice(
    store: Store, clock: FakeClock, neighbour_scope: str
) -> None:
    # Once superseded, the item is no longer its owner's to confirm.
    contested = make_item(Status.CONTESTED, claim="Retention is 30 days.", valid_from=JUNE1)
    store.insert([contested], actor="ingest")
    notice = notice_for_item(contested, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    store.put_notice(notice, actor="t")
    clock.tick(hours=1)
    if neighbour_scope == "same":
        cand = approved(store, claim="Retention is now 60 days.", valid_from=JUNE8)
    else:  # the candidate is wider: only the narrower neighbour changes
        cand = approved(
            store, scope=ORG, author=BOB, claim="Retention is 90 days.", valid_from=JUNE8
        )
    context = _context(store, clock, label="supersedes")
    [r] = ingest(store, [_signed(store, cand)], actor="t", context=context)
    assert r.outcome is WriteOutcome.WRITTEN
    got = _got(store, contested.core.id)
    assert (got.status, got.valid_to) == (Status.SUPERSEDED, JUNE8)
    assert store.list_notices("p1") == []
    assert store.get_notice(notice.id) == notice.replace(dismissed_at=clock.now)


@pytest.mark.parametrize("order", ["ingested_at", "id"])
def test_recheck_never_merges_a_same_scope_duplicate(
    store: Store, clock: FakeClock, order: str
) -> None:
    # The item ingested later links duplicate_of to the earlier one, whichever is re-checked;
    # on an ingested_at tie the larger id counts as the later.
    small, large = sorted(new_item_id() for _ in range(2))
    later_id, earlier_id = (small, large) if order == "ingested_at" else (large, small)
    _write_active(store, id=earlier_id, claim="Deploys happen on Tuesday.")
    if order == "ingested_at":
        clock.tick(minutes=5)
    _write_active(store, id=later_id, claim="We deploy every Tuesday.")
    context = _context(store, clock, label="duplicate")
    for item_id in (earlier_id, later_id):
        recheck(store, _got(store, item_id), context=context, actor="t")
    earlier, later = _got(store, earlier_id), _got(store, later_id)
    assert (earlier.status, earlier.links) == (Status.ACTIVE, [])
    assert (earlier.merged_sources, earlier.corroborated_by) == ([], [])
    assert (later.status, later.links) == (
        Status.ACTIVE,
        [Link(type=LinkType.DUPLICATE_OF, to_id=earlier_id)],
    )
    for item_id in (earlier_id, later_id):
        actions = _actions(store, item_id)
        assert "merge" not in actions and "discard_candidate" not in actions


@pytest.mark.parametrize("newer_scope", ["same", "wider"])
def test_recheck_supersedes_the_item_by_a_newer_neighbour_and_opens_no_dispute(
    store: Store, clock: FakeClock, newer_scope: str
) -> None:
    item = make_item(Status.CONTESTED, claim="Retention is 30 days.", valid_from=JUNE1)
    store.insert([item], actor="ingest")
    notice = notice_for_item(item, kind=NoticeKind.CONTESTED, recipient="p1", now=T0)
    store.put_notice(notice, actor="t")
    if newer_scope == "same":
        newer = _write_active(store, claim="Retention is now 60 days.", valid_from=JUNE15)
    else:
        newer = _write_active(
            store, scope=ORG, author=BOB, claim="Retention is 90 days.", valid_from=JUNE15
        )
    other = _write_active(store, claim="Retention is 45 days.", valid_from=JUNE8)
    labels = {newer.core.claim: "supersedes", other.core.claim: "contradicts"}
    context = _context(store, clock, classifier=_by_claim(labels))
    clock.tick(hours=1)

    recheck(store, _got(store, item.core.id), context=context, actor="t")

    got = _got(store, item.core.id)
    assert (got.status, got.valid_to) == (Status.SUPERSEDED, JUNE15)
    if newer_scope == "same":
        assert got.links == []
        assert _got(store, newer.core.id).links == [
            Link(type=LinkType.SUPERSEDES, to_id=item.core.id)
        ]
    else:  # stored on the narrower item, pointing at the wider one
        assert got.links == [Link(type=LinkType.SUPERSEDED_BY, to_id=newer.core.id)]
        assert _got(store, newer.core.id).links == []
    # Superseded in this re-check, so its contradiction opens no dispute.
    assert store.list_disputes(open_only=False) == []
    assert _got(store, other.core.id).status is Status.ACTIVE
    assert "supersede" in _actions(store, item.core.id)
    assert store.get_notice(notice.id) == notice.replace(dismissed_at=clock.now)


def test_recheck_opens_a_dispute_on_a_same_scope_contradiction(
    store: Store, clock: FakeClock
) -> None:
    item = _write_active(store, claim="The cache TTL is 60 seconds.")
    other = _write_active(store, claim="The cache TTL is 300 seconds.")
    recheck(store, item, context=_context(store, clock, label="contradicts"), actor="t")
    [dispute] = store.list_disputes()
    assert sorted(dispute.item_ids) == sorted([item.core.id, other.core.id])
    assert {_got(store, i).status for i in dispute.item_ids} == {Status.DISPUTED}


class _OutsideBatch:
    """A classify completer that answers contradicts, first opening a batch, which raises
    StoreError inside another one: so each call proves it runs outside any batch."""

    model_id = "outside-batch"

    def __init__(self, store: Store) -> None:
        self._store = store

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        with self._store.batch():
            pass
        return Completion(data={"label": "contradicts"}, usage=CALL)


def test_recheck_runs_its_classify_calls_outside_any_batch(store: Store, clock: FakeClock) -> None:
    item = _write_active(store, claim="The cache TTL is 60 seconds.")
    _write_active(store, claim="The cache TTL is 300 seconds.")
    role = ClassifyRole(_OutsideBatch(store), TokenBudget("classify", None))
    recheck(store, item, context=_context(store, clock, classifier=role), actor="t")
    assert len(store.list_disputes()) == 1


def test_the_source_marker_names_its_source() -> None:
    assert source_harvester_id("standup") == "source:standup"
    item = make_item(
        author=Author(
            person_id=None, display_name="standup", harvester_id=source_harvester_id("standup")
        )
    )
    assert source_name(item) == "standup" and is_team_source(item)
    assert source_name(make_item()) is None and not is_team_source(make_item())
    # A bare prefix still marks a team source (fail closed); callers compare with None.
    bare = make_item(author=Author(person_id=None, display_name="x", harvester_id="source:"))
    assert source_name(bare) == "" and is_team_source(bare) is True
