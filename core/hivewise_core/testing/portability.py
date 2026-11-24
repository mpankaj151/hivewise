"""Shared helpers of the portability tests: a store seeded with one of every record, the
erasures the round-trip matrix must hold, and the synthetic KB secret."""

from __future__ import annotations

import hmac
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from hivewise_core.erasure import forget_person
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import INGEST_READER, IngestContext, audit
from hivewise_core.matching import close_question
from hivewise_core.records import (
    AuditEvent,
    KeyRecord,
    MessageKind,
    MessageState,
    NeedsReviewChunk,
    Notice,
    NoticeKind,
    OutboxMessage,
    Person,
    SourceState,
    TombstoneKind,
    author_keys,
    forget_keys,
    keyed_hash,
)
from hivewise_core.review import accept
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    QuestionCore,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Store, StoreSnapshot
from hivewise_core.testing.erasure import context
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_HUMAN,
    BOB,
    T0,
    TEAM_PERSONS,
    FakeClock,
    agent_for,
    make_dispute,
    make_item,
    make_key,
    make_token,
)
from hivewise_core.testing.questions import make_question
from hivewise_core.testing.scope_leaks import CAROL
from hivewise_core.withdrawal import forget_item, retract

# The KB secret every portability test uses: synthetic, 64 hex digits.
SYNTHETIC_SECRET = "ab" * 32

# A sixth person, in team:platform and org:acme as Carol is. The seed erases them last.
PAT = Person(person_id="p9", display_name="Pat", teams=["platform"], org="acme")

# The persons seed_erasures erases, in team:platform and org:acme as Carol is
# (`ScopeGraph.from_persons` refuses a team in two orgs): Erin stays erased, Finn is re-created.
ERIN = Person(person_id="p5", display_name="Erin", teams=["platform"], org="acme")
FINN = Person(person_id="p6", display_name="Finn", teams=["platform"], org="acme")

_PLATFORM = Scope.parse("team:platform")
_FINANCE = Scope.parse("team:finance")
_ACME = Scope.parse("org:acme")

# The claim the seed inserts and then forgets.
_FORGOTTEN = "The cache TTL is 60 seconds."


def forgotten_claim() -> Item:
    """An item with the claim, scope and author of the one item seed_everything forgot."""
    return make_item(claim=_FORGOTTEN, scope=_PLATFORM, author=ALICE)


def _stones(store: Store, item: Item, keys: list[str | None]) -> list[str]:
    """The keyed hashes of the item's claim under each key, under the store's own secret,
    sorted: the order the tombstones written at one time list in."""
    __tracebackhide__ = True
    secret = store.get_meta().secret
    return sorted(keyed_hash(secret, item.content_hash, key) for key in keys)


def _retract(store: Store, item: Item) -> list[str]:
    """Retract the item and put a RETRACTION tombstone under each of its author keys; the
    stones' keyed hashes, sorted."""
    __tracebackhide__ = True
    store.update_state(item.core.id, status=Status.RETRACTED, actor="p1")
    hashes = _stones(store, item, [*author_keys(item.core.author)])
    for hashed in hashes:
        store.put_tombstone(item.core.id, hashed, TombstoneKind.RETRACTION)
    return hashes


def _merged(n: int, claim: str, author: Author) -> Item:
    """An item merge folds into a target: its own claim and its own source link."""
    source = Source(
        type="session", link=f"session://m{n}", excerpt=f"merged excerpt {n}", captured_at=T0
    )
    return make_item(claim=claim, author=author, sources=[source])


def _notice(
    recipient: str, kind: NoticeKind, item_id: str | None, n: int, clock: FakeClock
) -> Notice:
    return Notice.build(
        id=new_item_id(),
        recipient=recipient,
        kind=kind,
        item_id=item_id,
        source_link=f"notice://n{n}",
        excerpt=f"notice excerpt {n}",
        captured_at=clock.now,
        created_at=clock.now,
    )


def seed_everything(store: Store, clock: FakeClock) -> dict[str, list[str]]:
    """Write at least one of every record through the public Store calls, ticking the clock
    one minute between groups, and return the ids written, by StoreSnapshot field name, in
    the order that field lists them.

    Every field but `audit`, whose rows have no id, has an entry. A vote's id is
    `<item id>/<principal id>`, a cursor's `<connector>/<scope>`, a tombstone's its
    keyed_hash and a source state's its name. Items are named by their claims: A "Deploys
    are tagged on Monday.", B "Rollbacks need a ticket.", C "Finance closes the books on the
    fifth.", D "Every org service uses one SSO provider.", E "Staging is rebuilt nightly.",
    Q "Who owns the billing service?", R "The old VPN is still in use.", H "Incident
    reviews are blameless.", and the candidates "On-call rotates weekly.", "Feature flags
    expire after 90 days." and "Builds are cached for a day.". F, forgotten_claim()'s claim,
    is inserted and forgotten.
    """
    # Persons: the team, and Pat, who is erased last.
    for person in (*TEAM_PERSONS, PAT):
        store.put_person(person, actor="seed")
    clock.tick(minutes=1)

    # Keys and tokens: each key its own public key and key_id; p2's key and the bot revoked.
    alice_key = make_key("p1")
    bob_key = make_key("p2", public_key="E" * 43)
    store.put_key(alice_key, actor="seed")
    store.put_key(bob_key, actor="seed")
    store.revoke_key(bob_key.key_id, revoked_at=clock.now, actor="seed")
    person_token = make_token("person", "p1")
    bot = make_token("bot", None, secret_hash="1" * 64)
    store.put_token(person_token, actor="seed")
    store.put_token(bot, actor="seed")
    store.revoke_token(bot.token_id, revoked_at=clock.now, actor="seed")
    clock.tick(minutes=1)

    # Items.
    a = make_item(claim="Deploys are tagged on Monday.")
    b = make_item(claim="Rollbacks need a ticket.")
    c = make_item(
        Status.SUPERSEDED,
        claim="Finance closes the books on the fifth.",
        author=BOB,
        scope=_FINANCE,
        approval=Approval(approver="p2", approved_at=T0),
    ).replace(valid_to=clock.now)
    d = make_item(
        claim="Every org service uses one SSO provider.",
        author=CAROL,
        scope=_ACME,
        approval=Approval(approver="p3", approved_at=T0),
    )
    e = make_item(
        claim="Staging is rebuilt nightly.", approval=Approval(approver="p9", approved_at=T0)
    )
    q = make_item(
        Status.ANSWERED,
        kind=Kind.OPEN_QUESTION,
        claim="Who owns the billing service?",
        question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="kb://ask/1"),
    ).replace(
        question_state=QuestionState(assigned_expert="p3", answered_by="p1", closed_at=clock.now)
    )
    r = make_item(claim="The old VPN is still in use.")
    h = make_item(Status.HELD, claim="Incident reviews are blameless.").replace(
        signature="c2lnbmVkIGJ5IHAx", signer_key_id=alice_key.key_id
    )
    store.insert([a, b, c, d, e, q, r, h], actor="ingest")
    retraction_stones = _retract(store, r)
    clock.tick(minutes=1)

    # The forgotten claim: inserted, cited in Slack, then forgotten with its FORGET stones.
    f = forgotten_claim()
    store.insert([f], actor="ingest")
    clock.tick(minutes=1)
    audit(
        store,
        action="slack_answer",
        item_id=f.core.id,
        actor="p1",
        now=clock.now,
        related_id="C9:2",
    )
    clock.tick(minutes=1)
    forget_stones = _stones(store, f, forget_keys(f.core.author, everyone=False))
    store.forget(f.core.id, actor="p1")
    clock.tick(minutes=1)

    # Candidates: one waiting, one approved in place, one expired.
    waiting = make_item(Status.CANDIDATE, claim="On-call rotates weekly.")
    approved = make_item(
        Status.CANDIDATE, claim="Feature flags expire after 90 days.", author=CAROL
    )
    expired = make_item(Status.CANDIDATE, claim="Builds are cached for a day.")
    for candidate in (waiting, approved, expired):
        store.put_candidate(candidate)
    store.approve(approved.core.id, "p3")
    store.update_state(expired.core.id, status=Status.EXPIRED, actor="review")
    clock.tick(minutes=1)

    # Links.
    store.link(b.core.id, LinkType.RELATED, a.core.id, actor="ingest")
    store.link(a.core.id, LinkType.REFINES, b.core.id, actor="ingest")
    store.link(q.core.id, LinkType.ANSWERED_BY, d.core.id, actor="ingest")
    clock.tick(minutes=1)

    # Merges, interleaved across two targets: B's, A's, B's.
    merges = [
        (b, _merged(1, "Rollbacks always need a ticket.", BOB), "p2", None),
        (a, _merged(2, "Deploys get a tag every Monday.", CAROL), "p3", None),
        (b, _merged(3, "Each rollback needs a ticket.", ALICE), None, alice_key.key_id),
    ]
    merged_order: list[str] = []
    corroboration_order: list[str] = []
    for target, dup, corroborator, signer in merges:
        entry_ids = store.merge(
            target.core.id,
            dup.core.id,
            dup.core.sources,
            corroborator,
            author=dup.core.author,
            content_hash=dup.content_hash,
            signer_key_id=signer,
            actor="ingest",
        )
        merged_order.extend(entry_ids[:1])
        corroboration_order.extend(entry_ids[1:])
    clock.tick(minutes=1)

    # Votes.
    store.record_vote(a.core.id, ALICE_HUMAN, "helpful", actor="p1")
    store.record_vote(
        a.core.id,
        agent_for("p2"),
        "wrong",
        note="stale",
        flags=["injection_suspect"],
        actor="agent:p2",
    )
    votes = sorted(f"{a.core.id}/{principal}" for principal in ("p1", "agent:p2"))
    clock.tick(minutes=1)

    # Disputes: one open over A and B, one closed with a ruling.
    open_dispute = make_dispute([a.core.id, b.core.id], opened_at=clock.now)
    closed_dispute = make_dispute([e.core.id], opened_at=clock.now)
    store.open_dispute(open_dispute, actor="p1")
    store.open_dispute(closed_dispute, actor="p1")
    store.close_dispute(closed_dispute.id, closed_at=clock.now, ruling_id=new_item_id(), actor="p1")
    disputes = sorted([open_dispute, closed_dispute], key=lambda x: (x.opened_at, x.id))
    clock.tick(minutes=1)

    # Notices: a contested one naming A, and a co-contributor one, dismissed.
    contested = _notice("p1", NoticeKind.CONTESTED, a.core.id, 1, clock)
    co_contributor = _notice("p3", NoticeKind.CO_CONTRIBUTOR, None, 2, clock)
    store.put_notice(contested, actor="ingest")
    store.put_notice(co_contributor, actor="ingest")
    store.dismiss_notice(co_contributor.id, dismissed_at=clock.now, actor="p3")
    notices = sorted([contested, co_contributor], key=lambda x: (x.created_at, x.id))
    clock.tick(minutes=1)

    # A source opted in.
    state = SourceState.build(
        name="standup",
        scope="team:platform",
        owner="p1",
        digest="d" * 64,
        opted_in_at=clock.now,
        spend={"extract": 12},
    )
    store.put_source_state(state, actor="p1")
    clock.tick(minutes=1)

    # The outbox: a PENDING notice, a SENT dispute thread, a PENDING review queue.
    start = clock.now
    messages = [
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=contested.id,
            item_id=a.core.id,
            created_at=start,
            not_before=start,
        ),
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.DISPUTE_THREAD,
            recipients=["p1", "p3"],
            dispute_id=open_dispute.id,
            event="opened",
            created_at=start + timedelta(minutes=1),
            not_before=start + timedelta(minutes=1),
            state=MessageState.SENT,
            sent_at=start + timedelta(minutes=2),
            transport_ref="slack:C9:3",
            included=[b.core.id],
        ),
        OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.REVIEW_QUEUE,
            recipients=["p3"],
            source="standup",
            created_at=start + timedelta(minutes=3),
            not_before=start + timedelta(minutes=3),
        ),
    ]
    for message in messages:
        store.put_message(message, actor="notifier")
    clock.tick(minutes=1)

    # The needs-review bucket: two chunks of the source.
    chunks = [
        NeedsReviewChunk.build(
            id=new_item_id(),
            source="standup",
            scope="team:platform",
            link="meeting://standup/1",
            chunk_index=n,
            text=f'{{"speaker": "S1", "text": "Chunk {n} failed extraction."}}',
            error="ValidationError",
            created_at=clock.now,
        )
        for n in range(2)
    ]
    for chunk in chunks:
        store.put_needs_review(chunk, actor="worker")
    chunks.sort(key=lambda x: (x.created_at, x.id))
    clock.tick(minutes=1)

    # Cursors.
    store.set_cursor("sessions", "person:p1", "c1")
    store.set_cursor("source:standup", "team:platform", "c2")
    clock.tick(minutes=1)

    # Audit rows of the seed's own: one appended, one Slack answer citing A.
    store.append_audit(
        AuditEvent(
            time=clock.now,
            actor="agent:p1",
            on_behalf_of="p1",
            action="seed_note",
            item_id=None,
            related_id=None,
        )
    )
    audit(
        store,
        action="slack_answer",
        item_id=a.core.id,
        actor="p1",
        now=clock.now,
        related_id="C9:1",
    )
    clock.tick(minutes=1)

    # Last, so E still names p9 as its approver.
    store.delete_person("p9", actor="seed")

    return {
        "items": sorted(
            item.core.id for item in (a, b, c, d, e, q, r, h, waiting, approved, expired)
        ),
        "merged_order": merged_order,
        "corroboration_order": corroboration_order,
        "votes": votes,
        "tombstones": [*retraction_stones, *forget_stones],
        "cursors": ["sessions/person:p1", "source:standup/team:platform"],
        "persons": sorted(person.person_id for person in TEAM_PERSONS),
        "keys": sorted([alice_key.key_id, bob_key.key_id]),
        "tokens": sorted([person_token.token_id, bot.token_id]),
        "disputes": [dispute.id for dispute in disputes],
        "notices": [notice.id for notice in notices],
        "source_states": [state.name],
        "messages": [message.id for message in messages],
        "needs_review": [chunk.id for chunk in chunks],
        "erased": ["p9"],
    }


@dataclass(frozen=True)
class ErasedSeed:
    """What seed_erasures wrote, for the matrix's probes.

    `erased` is Erin's id and `recreated` Finn's; `kept_ids` the items Erin's erasure kept
    that still name her (the item she approved, the question she confirmed an answer to);
    `merged_id` the candidate ingest merged into a live item; `returned_id` the candidate put
    back for review under its own id; `forgotten` an Item with each forgotten claim, scope
    and author, for `tombstoned`."""

    erased: str
    recreated: str
    kept_ids: list[str]
    merged_id: str
    returned_id: str
    forgotten: list[Item]


def _ingested(store: Store, item: Item, approver: str, ctx: IngestContext) -> Item:
    """Queue `item` as a candidate, approve it as `approver` and write it through `ingest`;
    the item as stored. AssertionError when ingest does not write it."""
    store.put_candidate(item)
    approved = store.approve(item.core.id, approver)
    [result] = ingest(store, [approved], actor="ingest", context=ctx)
    assert result.outcome is WriteOutcome.WRITTEN, result
    stored = store.get(item.core.id, INGEST_READER)
    assert stored is not None
    return stored


def _accepted_as_merge(store: Store, item: Item, ctx: IngestContext) -> None:
    """Queue `item`, Carol's exact duplicate of a live item, and accept it from her own queue
    through `review.accept`, which merges it into that item. AssertionError otherwise."""
    store.put_candidate(item)
    report = accept(
        store,
        [item.core.id],
        reviewer="p3",
        approver="p3",
        actor="p3",
        include_flagged=False,
        context=ctx,
    )
    [result] = report.written
    assert result.outcome is WriteOutcome.MERGED, result


def seed_erasures(store: Store, clock: FakeClock) -> ErasedSeed:
    """Write, through core's own functions, after seed_everything, the erasures M5's plan
    requires the round-trip matrix to hold, ticking the clock one minute between groups.

    - Erin (p5) approves Alice's live item K, confirms an answer to Alice's question QE
      (`answered_by` p5), owns a dispute since closed, is the delegate of the source
      `retro`, holds a person token and owns a bot token; then `forget_person` erases her.
      K, QE, the dispute and the source state still name p5; her tokens are revoked.
    - Carol's exact duplicate of K is accepted and merged into K (`merged_id`); another of
      B is merged into B and then forgotten by its own id.
    - A candidate is approved, discarded as a push sink discards it, and put back for review
      under its own id (`returned_id`).
    - X is forgotten with `--everyone` and Y retracted.
    - Finn (p6) enrols a key, is erased, then re-created with a later key, so the store holds
      p6 in `persons` and not in `erased`.
    """
    for person in (ERIN, FINN):
        store.put_person(person, actor="seed")
    clock.tick(minutes=1)

    # Erin's records: an approval of Alice's item, an answer she confirmed, a dispute she
    # owned, a source she is the delegate of, and her two tokens.
    ctx = context(store, clock)
    k = _ingested(
        store,
        make_item(Status.CANDIDATE, claim="The release train leaves on Thursday."),
        "p5",
        ctx,
    )
    question = make_question("Who runs the release train?", status=Status.ACTIVE)
    store.insert([question], actor="ingest")
    with store.batch():
        close_question(store, question, k, confirmer="p5", context=ctx, actor="p5")
    clock.tick(minutes=1)
    dispute = make_dispute([k.core.id, new_item_id()], owner="p5", opened_at=clock.now)
    store.open_dispute(dispute, actor="p5")
    store.close_dispute(dispute.id, closed_at=clock.now, ruling_id=None, actor="p5")
    store.put_source_state(
        SourceState.build(
            name="retro",
            scope="team:platform",
            owner="p1",
            delegate="p5",
            digest="e" * 64,
            opted_in_at=clock.now,
        ),
        actor="p1",
    )
    store.put_token(make_token("person", "p5", secret_hash="2" * 64), actor="seed")
    store.put_token(make_token("bot", None, owner="p5", secret_hash="3" * 64), actor="seed")
    clock.tick(minutes=1)

    # Merges through ingest: Carol's duplicates of K (kept) and of B (forgotten below).
    merged = make_item(Status.CANDIDATE, claim=k.core.claim, author=CAROL)
    _accepted_as_merge(store, merged, ctx)
    forgotten_merge = make_item(Status.CANDIDATE, claim="Rollbacks need a ticket.", author=CAROL)
    _accepted_as_merge(store, forgotten_merge, ctx)
    clock.tick(minutes=1)

    # A candidate approved, discarded as a push sink discards it, and returned for review.
    returned = make_item(Status.CANDIDATE, claim="Canary deploys run for an hour.")
    store.put_candidate(returned)
    store.approve(returned.core.id, "p1")
    store.discard_candidate(returned.core.id, actor="p1")
    store.put_candidate(returned)
    clock.tick(minutes=1)

    # Withdrawals: X forgotten for everyone, Y retracted, the merged id forgotten on its own.
    x = _ingested(
        store, make_item(Status.CANDIDATE, claim="The build cache lives in S3."), "p1", ctx
    )
    y = _ingested(store, make_item(Status.CANDIDATE, claim="Hotfixes skip the freeze."), "p1", ctx)
    forget_item(store, x.core.id, person_id="p0", everyone=True, context=ctx, actor="p0")
    retract(store, y.core.id, person_id="p1", context=ctx, actor="p1")
    forget_item(
        store, forgotten_merge.core.id, person_id="p3", everyone=False, context=ctx, actor="p3"
    )
    clock.tick(minutes=1)

    # Erin and Finn erased; Finn re-created with a later key.
    store.put_key(make_key("p6", public_key="Y" * 43), actor="seed")
    for person_id in ("p5", "p6"):
        forget_person(store, person_id, runner="p0", context=context(store, clock), actor="p0")
        clock.tick(minutes=1)
    store.put_person(FINN, actor="p0", recreate=True)
    store.put_key(make_key("p6", public_key="Q" * 43, enrolled_at=clock.now), actor="p0")
    clock.tick(minutes=1)

    return ErasedSeed(
        erased="p5",
        recreated="p6",
        kept_ids=sorted([k.core.id, question.core.id]),
        merged_id=merged.core.id,
        returned_id=returned.core.id,
        forgotten=[
            make_item(claim=x.core.claim, scope=x.core.scope, author=x.core.author),
            make_item(claim=y.core.claim, scope=y.core.scope, author=y.core.author),
            make_item(
                claim=forgotten_merge.core.claim,
                scope=forgotten_merge.core.scope,
                author=CAROL,
            ),
        ],
    )


def restore_under_secret_of(target: Store, snapshot: StoreSnapshot, source: Store) -> None:
    """Restore the snapshot into `target`, setting its KB secret to the source store's."""
    __tracebackhide__ = True
    target.restore(snapshot, actor="op", secret=source.get_meta().secret)


def keyed_under_secret_of(source: Store, item: Item, author_key: str | None) -> str:
    """The keyed hash of the item's claim under the author key and the source store's KB
    secret: what a tombstone keyed under that secret holds."""
    __tracebackhide__ = True
    return keyed_hash(source.get_meta().secret, item.content_hash, author_key)


def same_secret(store: Store, other: Store) -> bool:
    """Whether the two stores hold one KB secret, compared in constant time."""
    __tracebackhide__ = True
    return hmac.compare_digest(store.get_meta().secret, other.get_meta().secret)


def assert_restored(
    source: StoreSnapshot,
    target: Store,
    *,
    before: int = 0,
    extra_keys: Sequence[KeyRecord] = (),
) -> None:
    """Assert that `target.snapshot()` equals `source` field by field, except that
    `audit[before:]` is `source.audit` followed by exactly one row whose action is `restore`,
    and that `keys` is `source.keys` plus `extra_keys`, by key id.

    `before` is how many audit rows the target held before the restore."""
    restored = target.snapshot()
    for name in StoreSnapshot.model_fields:
        if name in ("audit", "keys"):
            continue
        assert getattr(restored, name) == getattr(source, name), name
    keys = sorted([*source.keys, *extra_keys], key=lambda key: key.key_id)
    assert restored.keys == keys
    written = restored.audit[before:]
    assert written[:-1] == source.audit
    assert len(written) == len(source.audit) + 1
    assert written[-1].action == "restore"
