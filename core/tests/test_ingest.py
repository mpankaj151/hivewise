"""The ingest write path: tombstone check, exact-duplicate merge, classify and act per pair,
and write of approved items."""

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import Config, build_classifier
from hivewise_core.errors import CandidateError, StoreError
from hivewise_core.ingest import (
    DISAGREEMENT,
    WriteOutcome,
    WriteResult,
    ingest,
    tombstoned,
    write_approved,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage, data_payload
from hivewise_core.records import TombstoneKind, keyed_hash
from hivewise_core.schema import Author, Item, Link, LinkType, Source, Status, new_item_id
from hivewise_core.store import InsertResult, Store
from hivewise_core.testing.factories import ALICE, BOB, PLATFORM, SOLO, T0, FakeClock, make_item
from hivewise_sqlite.store import SqliteStore

JUNE1 = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
JUNE8 = datetime(2026, 6, 8, 9, 0, tzinfo=UTC)
JUNE15 = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)
JUNE29 = datetime(2026, 6, 29, 9, 0, tzinfo=UTC)
CALL = Usage(prompt_tokens=40, completion_tokens=5)  # what each scripted classify call costs


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    embedder, clock = FakeEmbedder(dimension=64), FakeClock()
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
    store: Store, older_from: datetime
) -> None:
    # A tie in valid_from makes the candidate the newer one, so it supersedes.
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=older_from)
    cand = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8)
    results = ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c, o = _got(store, cand.core.id), _got(store, older.core.id)
    assert (c.status, c.valid_to) == (Status.ACTIVE, None)
    assert c.links == [Link(type=LinkType.SUPERSEDES, to_id=older.core.id)]
    assert (o.status, o.valid_to, o.links) == (Status.SUPERSEDED, JUNE8, [])
    assert ("supersede", older.core.id) in [(e.action, e.item_id) for e in store.query_audit()]


def test_late_arriving_older_item_is_written_superseded(store: Store) -> None:
    newer = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE8)
    cand = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE1)
    ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
    assert _got(store, cand.core.id).status is Status.SUPERSEDED
    assert _got(store, cand.core.id).valid_to == newer.core.valid_from
    assert _got(store, cand.core.id).links == []
    n = _got(store, newer.core.id)
    assert (n.status, n.valid_to) == (Status.ACTIVE, None)
    assert n.links == [Link(type=LinkType.SUPERSEDES, to_id=cand.core.id)]


def test_candidate_between_two_supersedes_neighbours(store: Store) -> None:
    # A@JUNE1, B@JUNE15, candidate@JUNE8 supersedes A and is superseded by B.
    a = _write_active(store, claim="Deploys on Monday.", valid_from=JUNE1)
    b = _write_active(store, claim="Deploys on Wednesday.", valid_from=JUNE15)
    later = _write_active(store, claim="Deploys on Thursday.", valid_from=JUNE29)
    cand = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8)
    ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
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


def test_contradicts_links_both_directions_and_flags_both(store: Store) -> None:
    other = _write_active(store, claim="The cache TTL is 60 seconds.")
    cand = _approved_candidate(store, claim="The cache TTL is 300 seconds.")
    results = ingest(store, [cand], actor="a", classifier=_scripted("contradicts"), shortlist_k=10)
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c, o = _got(store, cand.core.id), _got(store, other.core.id)
    # Nothing is superseded: both stay live, each reachable from the other.
    assert (c.status, c.valid_to) == (o.status, o.valid_to) == (Status.ACTIVE, None)
    assert c.links == [Link(type=LinkType.RELATED, to_id=other.core.id)]
    assert o.links == [Link(type=LinkType.RELATED, to_id=cand.core.id)]
    assert c.flags == [DISAGREEMENT] and o.flags == [DISAGREEMENT]


def test_two_neighbours_each_get_their_own_action(store: Store) -> None:
    a = _write_active(store, claim="Deploys need a green build.", valid_from=JUNE1)
    b = _write_active(store, claim="Deploys run on Tuesday.", valid_from=JUNE1)
    cand = _approved_candidate(store, claim="Deploys run on Friday.", valid_from=JUNE8)
    labels = {a.core.claim: "refines", b.core.claim: "supersedes"}
    role = ClassifyRole(_ByExistingClaim(labels), TokenBudget("classify", None))
    ingest(store, [cand], actor="a", classifier=role, shortlist_k=10)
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


def test_duplicate_terminates_and_merges(store: Store) -> None:
    first = _write_active(store, claim="Deploys run on Tuesday.")
    second = _write_active(store, claim="Deploys run on Tuesdays.")
    cand = _approved_candidate(store, claim="Deploys run every Tuesday.", author=BOB)
    hits = store.neighbours(cand, 10, ["team:platform"])
    assert len(hits) == 2
    top = hits[0].item
    completer = _Repeating({"label": "duplicate"})
    role = ClassifyRole(completer, TokenBudget("classify", None))

    assert ingest(store, [cand], actor="p2", classifier=role, shortlist_k=10) == [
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


def test_adding_disagreement_keeps_existing_flags(store: Store) -> None:
    flagged = _write_active(store, claim="The cache TTL is 60 seconds.", flags=["low_confidence"])
    already = _write_active(
        store, claim="The cache TTL is 90 seconds.", flags=[DISAGREEMENT, "low_confidence"]
    )
    candidate = make_item(Status.CANDIDATE, claim="The cache TTL is 300 seconds.").model_copy(
        update={"flags": ["redaction_unverified"]}
    )
    store.put_candidate(candidate)
    cand = store.approve(candidate.core.id, "p1")
    ingest(store, [cand], actor="a", classifier=_scripted("contradicts"), shortlist_k=10)
    assert _got(store, flagged.core.id).flags == ["low_confidence", DISAGREEMENT]
    assert _got(store, already.core.id).flags == [DISAGREEMENT, "low_confidence"]
    # Contradicted twice, the candidate carries the flag once, beside its own.
    assert _got(store, cand.core.id).flags == ["redaction_unverified", DISAGREEMENT]


def test_offline_classifier_writes_plainly(store: Store) -> None:
    other = _write_active(store, claim="Deploys run on Tuesday.")
    before = _got(store, other.core.id)
    cand = _approved_candidate(store, claim="Deploys run on Friday.")
    classifier = build_classifier(Config())
    results = ingest(store, [cand], actor="a", classifier=classifier, shortlist_k=10)
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.WRITTEN)]
    c = _got(store, cand.core.id)
    assert (c.status, c.valid_to, c.links, c.flags) == (Status.ACTIVE, None, [], [])
    assert _got(store, other.core.id) == before
    assert classifier.budget.spent > 0  # a "fake" role is never capped, but its spend counts


def test_tombstone_and_exact_duplicate_settle_before_any_classify_call(store: Store) -> None:
    live = _write_active(store)
    _write_active(store, claim="Deploys need a green build.")
    duplicate = approved(store, claim="deploys happen on TUESDAY", author=BOB)
    forgotten = approved(store, claim="Releases freeze on Friday.")
    secret = store.get_meta().secret
    store.put_tombstone(
        new_item_id(), keyed_hash(secret, forgotten.content_hash, None), TombstoneKind.FORGET
    )
    completer = _Repeating({"label": "supersedes"})
    role = ClassifyRole(completer, TokenBudget("classify", None))
    assert ingest(store, [duplicate, forgotten], actor="a", classifier=role, shortlist_k=10) == [
        WriteResult(id=duplicate.core.id, outcome=WriteOutcome.MERGED, target_id=live.core.id),
        WriteResult(id=forgotten.core.id, outcome=WriteOutcome.BLOCKED, reason="tombstone"),
    ]
    assert completer.calls == 0
    assert _got(store, live.core.id).status is Status.ACTIVE


def test_pair_actions_apply_only_to_a_fresh_write(store: Store) -> None:
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    cand = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8)
    ingest(store, [cand], actor="a", classifier=_scripted("unrelated"), shortlist_k=10)
    # A resend writes nothing new, so its pairs change nothing either.
    results = ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
    assert results == [WriteResult(id=cand.core.id, outcome=WriteOutcome.NOOP)]
    assert _got(store, older.core.id).status is Status.ACTIVE
    assert _got(store, cand.core.id).links == []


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
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    cand = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8)
    seen: list[Status] = []
    # The candidate supersedes the neighbour: update_state(SUPERSEDED), then link. The link
    # fails, by when the neighbour's state change is already written inside the batch.
    monkeypatch.setattr(
        store,
        "link",
        _fails_once(store.link, before=lambda: seen.append(_got(store, older.core.id).status)),
    )
    with pytest.raises(StoreError, match="went away"):
        ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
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
    results = ingest(store, [cand], actor="a", classifier=_scripted("supersedes"), shortlist_k=10)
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
    store: Store, monkeypatch: pytest.MonkeyPatch, claim: str, label: str
) -> None:
    # The exact duplicate merges in the first settle; the classified one mid-loop.
    target = _write_active(store, claim="Deploys happen on Tuesday.")
    cand = approved(store, claim=claim, author=BOB)
    assert (cand.content_hash == target.content_hash) is (label == "unrelated")
    monkeypatch.setattr(store, "discard_candidate", _fails_once(store.discard_candidate))
    with pytest.raises(StoreError, match="went away"):
        ingest(store, [cand], actor="p2", classifier=_scripted(label), shortlist_k=10)

    t = _got(store, target.core.id)
    assert (t.merged_sources, t.corroborated_by) == ([], [])
    assert [e.action for e in store.query_audit(item_id=target.core.id)] == ["insert"]
    [pending] = store.list_candidates("p2")
    assert pending.core.id == cand.core.id and pending.core.approval is not None
    assert pending.status is Status.CANDIDATE

    # A retry once the failure clears merges it exactly once.
    assert ingest(store, [cand], actor="p2", classifier=_scripted(label), shortlist_k=10) == [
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
def test_no_classify_call_runs_inside_a_batch(store: Store, label: str) -> None:
    _write_active(store, claim="Deploys on Tuesday.", valid_from=JUNE1)
    _write_active(store, claim="Deploys need a green build.", valid_from=JUNE1)
    first = _approved_candidate(store, claim="Deploys on Friday.", valid_from=JUNE8)
    second = _approved_candidate(store, claim="Deploys on Monday.", valid_from=JUNE15)
    probe = _BatchProbe(store, label)
    role = ClassifyRole(probe, TokenBudget("classify", None))
    ingest(store, [first, second], actor="a", classifier=role, shortlist_k=10)
    assert probe.inside and not any(probe.inside)
