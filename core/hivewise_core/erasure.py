"""Erasing a person (spec Erasure > `kb forget --person <id>`).

`forget_person` erases everything the person wrote, resolved before their Person record goes:
every item they authored (linked to their id, or unlinked and named by one of their confirmed
speaker names, decision 2) and every item in their own `person:<id>` scope (decision 1);
every source of theirs merged into someone else's item, with their corroborations there; and
every held item their keys signed that someone else wrote, declined. A kept row is forgotten
with tombstones under every author key of the erasure (`person_stones`, decision 3); a
candidate or expired row goes with none (decision 4). Corroborators who read an item are told.

Then the person themself goes, in the same batch: their votes (each item's trust recomputed),
their tokens (revoked), their notices and direct messages, their keys and their Person
record, whose id joins the store's erased-persons set, so no write in flight brings them back
(ruling R10-1). Team sources they own are listed, not changed (decision 7).

One batch holds every write, in the context of the team without the person, so no notice,
routing or reader check names them; the re-checks and the reroutes of the questions and
disputes they held run after it commits (the Erasure constraints' "one batch, then the
model"). Authority is core's: the person, or an admin.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Sequence

from pydantic import BaseModel

from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    IngestContext,
    audit,
    recall_for_item,
    retire_message,
)
from hivewise_core.questions import reroute_open_questions
from hivewise_core.records import (
    KeyRecord,
    MessageKind,
    MessageState,
    OutboxMessage,
    Person,
    TokenRecord,
    TombstoneKind,
    Vote,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import Author, Item, MergedSource, Status, normalise_claim
from hivewise_core.store import Store
from hivewise_core.trust import compute_trust
from hivewise_core.withdrawal import (
    _co_contributor_notices,
    _decline_writes,
    _forget_tombstones,
    _unmerge,
    _withdraw_writes,
    recheck_all,
)

_NOT_THE_PERSON = "not the person or an admin"

# A row of these statuses is someone's private review queue: removed with no tombstone.
_UNKEPT = frozenset({Status.CANDIDATE, Status.EXPIRED})

# The states of a message to the person that is retired: what may still be sent, or was sent
# or tried.
_RETIRED_STATES = frozenset({MessageState.PENDING, MessageState.SENT, MessageState.FAILED})

# The kinds of message addressed to one person alone.
_DIRECT_KINDS = frozenset({MessageKind.NOTICE, MessageKind.REVIEW_QUEUE})


class PersonPlan(BaseModel):
    """What erasing the person will touch, read before anything is written."""

    person: Person
    authored: list[Item]  # items_of_person, by id
    merged: list[tuple[str, MergedSource]]  # theirs, in targets that are not `authored`
    merged_on_authored: list[tuple[str, MergedSource]]  # theirs, in targets that are `authored`
    corroborations: list[tuple[str, str]]  # theirs, in targets that are not `authored`
    held_signed: list[Item]  # HELD, signed by a key of theirs, not `authored`
    keys: list[KeyRecord]
    tokens: list[TokenRecord] = []  # owned or bound, revoked or not
    votes: list[Vote] = []  # cast by them, or by any token of theirs (decision 5)
    sources_owned: list[str] = []  # team sources they own or are the delegate of


class PersonErasure(BaseModel):
    """What one `forget_person` did: ids and counts, unfiltered. Core's own result; a
    caller shows it only through Task 7's views."""

    person_id: str
    forgotten: list[str]  # rows erased with tombstones, by id
    discarded: list[str]  # candidate and expired rows, by id
    unmerged: list[tuple[str, str]]  # (target id, merged item id)
    merged_forgotten: list[tuple[str, str]]  # (authored target id, their merged item id)
    declined: list[str]  # held items their keys signed and they did not write
    found_in_batch: list[str]  # erased ids the in-batch read found and the given plan did not
    tombstones: int
    restored: list[str]
    rechecked: list[str]
    deferred: list[str]
    notified: list[str]  # co-contributors sent a notice, in write order
    keys: list[str] = []  # their keys deleted, by id
    tokens: list[str] = []  # their tokens, every one now revoked, by id
    votes: int = 0  # their votes deleted
    notices: int = 0  # notices to them deleted
    retired: list[str] = []  # their direct messages `retire_message` wrote, by id
    questions_rerouted: list[str] = []
    disputes_rerouted: list[str] = []
    sources_owned: list[str] = []  # listed, not changed (decision 7)
    reroute_deferred: bool = False  # a reroute after the batch failed, audited


def authorise_person_erasure(
    store: Store, person_id: str, *, runner: str, context: IngestContext, actor: str
) -> Person:
    """The person to erase, once the runner may: the person themself, or an admin of
    `context.graph`.

    Anyone else gets `NotAuthorised`, audited `refused_forget_person` outside any batch, with
    the person's id as `related_id` only when that person is stored, so no caller text
    reaches the log. An authorised runner naming no stored person gets `NotFound`,
    unaudited. It writes nothing else.
    """
    if runner != person_id and not context.graph.is_admin(runner):
        stored = store.get_person(person_id)
        audit(
            store,
            action="refused_forget_person",
            item_id=None,
            related_id=None if stored is None else person_id,
            actor=actor,
            now=context.now(),
        )
        raise NotAuthorised(_NOT_THE_PERSON)
    person = store.get_person(person_id)
    if person is None:
        raise NotFound(person_id)
    return person


def resolve_person(store: Store, person: Person) -> PersonPlan:
    """What erasing `person` touches, as the store holds it now; it only reads.

    `authored` is `items_of_person` under their speaker names. One
    `merged_sources_of_person` read under the same names gives `merged` (targets not
    `authored`) and `merged_on_authored` (targets `authored`), so a speaker-name entry ingest
    merged into someone else's item is theirs too; `corroborations` leaves out `authored`
    targets as well. `held_signed` is each HELD item a key of theirs signed that is not
    `authored`, once, by id.

    `tokens` is every token they own or are bound to. `votes` is every vote cast by them or
    by a token of theirs (decision 5): its principal's person is theirs, or its principal id
    is theirs, `agent:<their id>`, or `agent:<token id>` or `bot:<token id>` of one of those
    tokens. `sources_owned` names each stored team source whose owner or delegate they are.
    """
    person_id = person.person_id
    names = person.identities.speaker_names
    authored = store.items_of_person(person_id, names=names)
    own = {item.core.id for item in authored}
    entries = store.merged_sources_of_person(person_id, names=names)
    keys = store.list_keys(person_id)
    held: dict[str, Item] = {}
    for key in keys:
        for item in store.items_signed_by(key.key_id):
            if item.status is Status.HELD and item.core.id not in own:
                held.setdefault(item.core.id, item)
    tokens = store.list_tokens(person_id)
    principal_ids = [
        person_id,
        f"agent:{person_id}",
        *(f"{prefix}:{token.token_id}" for token in tokens for prefix in ("agent", "bot")),
    ]
    return PersonPlan(
        person=person,
        authored=authored,
        merged=[(target, entry) for target, entry in entries if target not in own],
        merged_on_authored=[(target, entry) for target, entry in entries if target in own],
        corroborations=[
            (target, entry_id)
            for target, entry_id in store.corroborations_of_person(person_id)
            if target not in own
        ],
        held_signed=[held[item_id] for item_id in sorted(held)],
        keys=keys,
        tokens=tokens,
        votes=store.votes_of(principal_ids, person_id=person_id),
        sources_owned=[
            state.name
            for state in store.list_source_states()
            if person_id in (state.owner, state.delegate)
        ],
    )


def _union[T](first: Sequence[T], second: Sequence[T], key: Callable[[T], object]) -> list[T]:
    """`first`, then each entry of `second` whose key `first` lacks."""
    seen = {key(entry) for entry in first}
    return [*first, *(entry for entry in second if key(entry) not in seen)]


def union_plans(first: PersonPlan, second: PersonPlan) -> PersonPlan:
    """Each list of `first`, then the entries of `second` it lacks; `person` is `second`'s.

    Compared by item id (`authored`, `held_signed`), entry id (`merged`,
    `merged_on_authored`), pair (`corroborations`), key id, token id, (item id, principal id)
    for votes, and name for `sources_owned`.
    """
    return PersonPlan(
        person=second.person,
        authored=_union(first.authored, second.authored, lambda item: item.core.id),
        merged=_union(first.merged, second.merged, lambda pair: pair[1].entry_id),
        merged_on_authored=_union(
            first.merged_on_authored, second.merged_on_authored, lambda pair: pair[1].entry_id
        ),
        corroborations=_union(first.corroborations, second.corroborations, lambda pair: pair),
        held_signed=_union(first.held_signed, second.held_signed, lambda item: item.core.id),
        keys=_union(first.keys, second.keys, lambda key: key.key_id),
        tokens=_union(first.tokens, second.tokens, lambda token: token.token_id),
        votes=_union(first.votes, second.votes, lambda vote: (vote.item_id, vote.principal.id)),
        sources_owned=_union(first.sources_owned, second.sources_owned, lambda name: name),
    )


def person_stones(
    store: Store, item_id: str, content_hash: str, person: Person, author: Author
) -> int:
    """A FORGET tombstone for the item at `content_hash` under each erasure key the row's own
    forget did not already write; how many it wrote.

    The keys are `person:<id>`, the normalised display name recorded on the item (or entry),
    and each of the person's speaker names, normalised (decision 3), less `author_keys(author)`.
    """
    wanted = [
        f"person:{person.person_id}",
        f"name:{normalise_claim(author.display_name)}",
        *(f"name:{normalise_claim(name)}" for name in person.identities.speaker_names),
    ]
    written = set(author_keys(author))
    keys = [key for key in dict.fromkeys(wanted) if key not in written]
    secret = store.get_meta().secret
    for key in keys:
        store.put_tombstone(item_id, keyed_hash(secret, content_hash, key), TombstoneKind.FORGET)
    return len(keys)


def _groups(
    entries: Iterable[tuple[str, MergedSource]],
) -> dict[tuple[str, str], list[MergedSource]]:
    """The entries by (target id, merged item id), in first-seen order."""
    grouped: dict[tuple[str, str], list[MergedSource]] = {}
    for target_id, entry in entries:
        grouped.setdefault((target_id, entry.item_id), []).append(entry)
    return grouped


def _found_in_batch(plan: PersonPlan, fresh: PersonPlan) -> list[str]:
    """The erased ids `fresh` found and `plan` did not, sorted: rows, merged item ids and held
    items."""

    def erased(found: PersonPlan) -> set[str]:
        rows = {item.core.id for item in [*found.authored, *found.held_signed]}
        return rows | {entry.item_id for _, entry in [*found.merged, *found.merged_on_authored]}

    return sorted(erased(fresh) - erased(plan))


@dataclasses.dataclass
class _Erasing:
    """What one erasure's batch has done so far, as `forget_person` gathers it."""

    person: Person
    runner: str
    context: IngestContext  # the team without the person
    actor: str
    forgotten: list[str] = dataclasses.field(default_factory=list)
    discarded: list[str] = dataclasses.field(default_factory=list)
    unmerged: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    merged_forgotten: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    declined: list[str] = dataclasses.field(default_factory=list)
    restored: list[str] = dataclasses.field(default_factory=list)
    notified: list[str] = dataclasses.field(default_factory=list)
    to_recheck: set[str] = dataclasses.field(default_factory=set)
    tombstones: int = 0
    keys: list[str] = dataclasses.field(default_factory=list)
    tokens: list[str] = dataclasses.field(default_factory=list)
    votes: int = 0
    notices: int = 0
    retired: list[str] = dataclasses.field(default_factory=list)


def forget_person(
    store: Store,
    person_id: str,
    *,
    runner: str,
    context: IngestContext,
    actor: str,
    plan: PersonPlan | None = None,
) -> PersonErasure:
    """Erase everything the person wrote (`kb forget --person <id>`); what was done.

    `authorise_person_erasure` first, then the plan (`resolve_person` when none is given),
    then one batch. Its first act is to read the person and resolve them again (`NotFound`
    when they are gone), since on Postgres the writer lock is taken only when the batch
    starts, and a push, a harvest or a `kb_add` may have committed since the plan was read.
    It erases the union of both plans and lists in `found_in_batch` what only the fresh read
    found. Every write runs in the context of the team without the person, in this order:

    1. each authored row, by id, read again and skipped when gone (`_erase_row`);
    2. their merged entries in other items that the fresh read still finds, then their
       corroborations there (`_erase_merged_entries`);
    3. each held item their keys signed and someone else wrote that is still held:
       declined (`_decline_writes`), with no tombstone;
    4. the person themself, after every item write so that nothing written during them
       survives (`_erase_person_records`): their votes, their tokens, their notices and
       direct messages, their keys, then their Person record (`delete_person`);
    5. audited `forget_person` with the person's id as `related_id`.

    After the batch commits, every id the writes unlinked is re-checked, sorted, in that
    same context. Then the open disputes and questions are routed again in it
    (`reroute_open_disputes`, `reroute_open_questions`), each of which opens its own
    batches; a `HivewiseError` from either is audited `reroute_deferred` outside any batch
    and reported, never raised, since the erasure has committed.
    """
    person = authorise_person_erasure(store, person_id, runner=runner, context=context, actor=actor)
    if plan is None:
        plan = resolve_person(store, person)
    team = dataclasses.replace(context, graph=context.graph.without(person_id))
    with store.batch():
        fresh = resolve_person(store, _stored_person(store, person_id))
        erasing = union_plans(plan, fresh)
        done = _Erasing(person=fresh.person, runner=runner, context=team, actor=actor)
        for planned in sorted(erasing.authored, key=lambda item: item.core.id):
            _erase_row(store, planned.core.id, erasing.merged_on_authored, done)
        _erase_merged_entries(store, erasing, fresh, done)
        still_held = {item.core.id for item in fresh.held_signed}
        for held in erasing.held_signed:
            if held.core.id not in still_held:
                continue
            report, ids = _decline_writes(
                store, held.core.id, runner=runner, context=team, actor=actor
            )
            done.declined.append(held.core.id)
            done.restored.extend(report.restored)
            done.notified.extend(report.notified)
            done.to_recheck.update(ids)
        _erase_person_records(store, erasing, done)
        audit(
            store,
            action="forget_person",
            item_id=None,
            related_id=person_id,
            actor=actor,
            now=team.now(),
        )
    rechecked, deferred = recheck_all(store, sorted(done.to_recheck), context=team, actor=actor)
    rerouted = _Rerouted()
    try:
        rerouted.disputes = [
            dispute.id for dispute in reroute_open_disputes(store, context=team, actor=actor)
        ]
    except HivewiseError:
        _defer_reroute(store, person_id, team, actor, rerouted)
    try:
        rerouted.questions = [
            question.core.id
            for question in reroute_open_questions(store, context=team, actor=actor)
        ]
    except HivewiseError:
        _defer_reroute(store, person_id, team, actor, rerouted)
    # A row an earlier withdrawal restored may be one a later step removed.
    removed = {*done.forgotten, *done.discarded, *done.declined}
    return PersonErasure(
        person_id=person_id,
        forgotten=sorted(done.forgotten),
        discarded=sorted(done.discarded),
        unmerged=done.unmerged,
        merged_forgotten=done.merged_forgotten,
        declined=sorted(done.declined),
        found_in_batch=_found_in_batch(plan, fresh),
        tombstones=done.tombstones,
        restored=[item_id for item_id in done.restored if item_id not in removed],
        rechecked=rechecked,
        deferred=deferred,
        notified=done.notified,
        keys=done.keys,
        tokens=done.tokens,
        votes=done.votes,
        notices=done.notices,
        retired=done.retired,
        questions_rerouted=rerouted.questions,
        disputes_rerouted=rerouted.disputes,
        sources_owned=erasing.sources_owned,
        reroute_deferred=rerouted.deferred,
    )


@dataclasses.dataclass
class _Rerouted:
    """What the reroutes after the batch did."""

    disputes: list[str] = dataclasses.field(default_factory=list)
    questions: list[str] = dataclasses.field(default_factory=list)
    deferred: bool = False


def _defer_reroute(
    store: Store, person_id: str, team: IngestContext, actor: str, rerouted: _Rerouted
) -> None:
    """A reroute after the batch failed: audited `reroute_deferred`, outside any batch, with
    the person's id as `related_id`, and reported. The next reroute sweep does it."""
    audit(
        store,
        action="reroute_deferred",
        item_id=None,
        related_id=person_id,
        actor=actor,
        now=team.now(),
    )
    rerouted.deferred = True


def _erase_person_records(store: Store, erasing: PersonPlan, done: _Erasing) -> None:
    """Step 4, inside the erasure's batch: the person's own records, in this order.

    1. Each vote of `erasing.votes` still stored is deleted; then each item that lost one
       and still has a row has its trust recomputed from its remaining votes. Its status is
       not changed: a contested item stays contested.
    2. Each of their tokens not yet revoked is revoked at the context's now.
    3. Every notice to them is deleted, then each of their direct messages still PENDING,
       SENT or FAILED goes through `retire_message`: a `NOTICE` or `REVIEW_QUEUE` message
       addressed to them, and a `DISPUTE_THREAD` `ruled` message to them alone (decision 6:
       a group thread is the notifier's).
    4. Each key is deleted, then the Person record (`delete_person`), which adds their id to
       the store's erased-persons set.
    """
    person_id = done.person.person_id
    team, actor = done.context, done.actor
    lost: dict[str, None] = {}
    for vote in erasing.votes:
        if store.delete_vote(vote.item_id, vote.principal.id, actor=actor):
            done.votes += 1
            lost[vote.item_id] = None
    for item_id in lost:
        item = store.get(item_id, INGEST_READER)
        if item is None:
            continue
        trust = compute_trust(item, store.list_votes(item_id), authority=team.source_authority)
        store.update_state(item_id, trust=trust, actor=actor)
    for token in erasing.tokens:
        current = store.get_token(token.token_id)
        if current is not None and current.revoked_at is None:
            store.revoke_token(token.token_id, revoked_at=team.now(), actor=actor)
        done.tokens.append(token.token_id)
    done.notices = store.delete_notices_to(person_id, actor=actor)
    # The scope of each row this erasure may have forgotten, discarded or declined, for each
    # retired row's record.
    touched = [*erasing.authored, *erasing.held_signed]
    known = {item.core.id: str(item.core.scope) for item in touched}
    for message in store.list_messages(recipient=person_id, states=_RETIRED_STATES):
        if not _direct(message, person_id):
            continue
        if retire_message(store, message, now=team.now(), actor=actor, known=known) is not None:
            done.retired.append(message.id)
    for key in erasing.keys:
        if store.delete_key(key.key_id, actor=actor):
            done.keys.append(key.key_id)
    store.delete_person(person_id, actor=actor)


def _direct(message: OutboxMessage, person_id: str) -> bool:
    """Whether the message is the person's own: a notice or review-queue message, or a
    dispute's `ruled` message to them alone."""
    if message.kind in _DIRECT_KINDS:
        return True
    return (
        message.kind is MessageKind.DISPUTE_THREAD
        and message.event == "ruled"
        and message.recipients == [person_id]
    )


def _stored_person(store: Store, person_id: str) -> Person:
    """The stored person; NotFound when there is none."""
    person = store.get_person(person_id)
    if person is None:
        raise NotFound(person_id)
    return person


def _erase_row(
    store: Store,
    item_id: str,
    merged_on_authored: Sequence[tuple[str, MergedSource]],
    done: _Erasing,
) -> None:
    """Erase one row the person wrote, or one in their own scope; skipped when it is gone.

    A candidate is discarded and an expired row deleted, each after its messages are
    recalled and followed by deleting its notices, with no tombstone (decision 4). Any other
    is withdrawn (`_withdraw_writes`), its `remove` writing, first, for each merged item of
    theirs on the row (ingest merges a duplicate under the incoming item's own hash and a
    self-restatement with no corroborator, so the row's own stones do not cover it) its
    stones and a `forget_merged` audit row with the row as `related_id`; then the row's
    forget, `person_stones`, the deletion of its notices and its co-contributors' notices.
    """
    item = store.get(item_id, INGEST_READER)
    if item is None:
        return
    team, actor = done.context, done.actor
    if item.status in _UNKEPT:
        recall_for_item(store, item_id, now=team.now(), actor=actor, scope=str(item.core.scope))
        if item.status is Status.CANDIDATE:
            store.discard_candidate(item_id, actor=actor)
        else:
            store.delete_item(item_id, actor=actor)
        store.delete_notices_for(item_id, actor=actor)
        done.discarded.append(item_id)
        return
    on_row = {entry.entry_id for entry in item.merged_sources}
    theirs = _groups(
        (target_id, entry)
        for target_id, entry in merged_on_authored
        if target_id == item_id and entry.entry_id in on_row
    )

    def remove() -> int:
        written = 0
        for (_, merged_id), group in theirs.items():
            written += _stone_merged(store, merged_id, group[0], done.person)
            audit(
                store,
                action="forget_merged",
                item_id=merged_id,
                related_id=item_id,
                actor=actor,
                now=team.now(),
            )
            done.merged_forgotten.append((item_id, merged_id))
        written += store.forget(item_id, actor=actor, everyone=False).tombstones
        written += person_stones(store, item_id, item.content_hash, done.person, item.core.author)
        store.delete_notices_for(item_id, actor=actor)
        done.notified.extend(
            _co_contributor_notices(store, item, runner=done.runner, context=team, actor=actor)
        )
        return written

    written, report, ids = _withdraw_writes(
        store, item_id, context=team, actor=actor, remove=remove
    )
    done.tombstones += written
    done.forgotten.append(item_id)
    done.restored.extend(report.restored)
    done.to_recheck.update(ids)


def _erase_merged_entries(
    store: Store, erasing: PersonPlan, fresh: PersonPlan, done: _Erasing
) -> None:
    """Remove the person's merged entries from other items, then their corroborations there.

    Only an entry the in-batch read still finds is touched: its target still has a row and
    still holds it, as `fresh.merged` does. Per (target id, merged item id): one `_unmerge`
    of all its entry ids, which recomputes the target's trust; its stones, from its first
    entry; one `forget_merged` audit row with the target as `related_id`; and one pair in
    `unmerged`. Then each of their corroborations `fresh.corroborations` holds, through
    `_unmerge`.
    """
    team, actor = done.context, done.actor
    still_merged = {entry.entry_id for _, entry in fresh.merged}
    groups = _groups(
        (target_id, entry) for target_id, entry in erasing.merged if entry.entry_id in still_merged
    )
    for (target_id, merged_id), group in groups.items():
        _unmerge(store, [(target_id, entry.entry_id) for entry in group], context=team, actor=actor)
        done.tombstones += _stone_merged(store, merged_id, group[0], done.person)
        audit(
            store,
            action="forget_merged",
            item_id=merged_id,
            related_id=target_id,
            actor=actor,
            now=team.now(),
        )
        done.unmerged.append((target_id, merged_id))
    still_corroborating = set(fresh.corroborations)
    _unmerge(
        store,
        [pair for pair in erasing.corroborations if pair in still_corroborating],
        context=team,
        actor=actor,
    )


def _stone_merged(store: Store, merged_id: str, entry: MergedSource, person: Person) -> int:
    """The forget stones of one merged item of the person's, from its entry: under the
    entry author's keys and `person_stones`; how many were written."""
    written = _forget_tombstones(store, merged_id, entry.content_hash, entry.author, everyone=False)
    return written + person_stones(store, merged_id, entry.content_hash, person, entry.author)
