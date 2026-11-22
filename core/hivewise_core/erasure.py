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
disputes they held, and a fresh `contested` notice to the next topic owner for each item
still contested whose notice they held, run after it commits (the Erasure constraints' "one
batch, then the model"). Authority is core's: the person, or an admin.

The report (`forget_reported`, `forget_person_reported`) shows claim text, sources and
co-contributor names only for an item the runner's reader reads, read before the erasure,
and ids and counts for every other; a candidate or expired row is shown only to the person
whose review queue it sits in. It lists each message that carried an erased item or was
addressed to the erased person, a ref only to a reader of every scope its record names
(rulings R3-1 and R4-1). It is never stored: `erasure_status` rebuilds its messages later
from the outbox, for the eraser or an admin.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Literal

from pydantic import BaseModel

from hivewise_core.config import SourceConfig
from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound
from hivewise_core.feedback import notify_contested_owner
from hivewise_core.ingest_context import (
    INGEST_READER,
    KEPT_REPLY_TRANSPORT,
    IngestContext,
    audit,
    is_team_source,
    recall_for_item,
    retire_message,
)
from hivewise_core.privacy.pipeline import MEMORY_SOURCE, SESSION_SOURCE, TEAM_SOURCE_TYPES
from hivewise_core.questions import reroute_open_questions
from hivewise_core.records import (
    KeyRecord,
    MessageKind,
    MessageState,
    NoticeKind,
    OutboxMessage,
    Person,
    TokenRecord,
    TombstoneKind,
    Vote,
    author_keys,
    keyed_hash,
)
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Author, Item, MergedSource, Source, Status, normalise_claim
from hivewise_core.serving import CitationSource
from hivewise_core.sources import reviews_candidate, sources_reviewed_by
from hivewise_core.store import Reader, Store, in_message_order
from hivewise_core.trust import compute_trust
from hivewise_core.wire import (
    ERASURE_SURFACES,
    ErasedItemView,
    ErasureReportView,
    MessageLine,
    PersonRecordsView,
    WithdrawalSummary,
)
from hivewise_core.withdrawal import (
    WithdrawalReport,
    _co_contributor_notices,
    _decline_writes,
    _forget_tombstones,
    _unmerge,
    _withdraw_writes,
    forget_item,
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


def resolve_person(
    store: Store, person: Person, *, sources: Sequence[SourceConfig] = ()
) -> PersonPlan:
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
    tokens. `sources_owned` names each stored team source whose owner or delegate they are,
    then each of `sources` (the configured `[[sources]]`) not named yet whose owner or
    delegate they are, so a source never opted in, with no stored state, is listed too.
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
        sources_owned=list(
            dict.fromkeys(
                [
                    *(
                        state.name
                        for state in store.list_source_states()
                        if person_id in (state.owner, state.delegate)
                    ),
                    *(
                        config.name
                        for config in sources
                        if person_id in (config.owner, config.delegate)
                    ),
                ]
            )
        ),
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
    contested: list[str] = dataclasses.field(default_factory=list)  # their contested notices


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
    and reported, never raised, since the erasure has committed. Last, each item an
    undismissed `contested` notice to them was about that is still contested gets a fresh
    one for the topic owner routing now finds (`_renotify_contested`).
    """
    person = authorise_person_erasure(store, person_id, runner=runner, context=context, actor=actor)
    if plan is None:
        plan = resolve_person(store, person, sources=context.sources)
    team = dataclasses.replace(context, graph=context.graph.without(person_id))
    with store.batch():
        fresh = resolve_person(store, _stored_person(store, person_id), sources=context.sources)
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
    _renotify_contested(store, done.contested, team, actor)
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
    the person's id as `related_id`, and reported. The server's next question sweep
    (`ServerContext.sweep_questions`, on a request or a worker tick) routes both again; on a
    local store, `kb status` and `kb disputes` route the disputes and `kb questions` the
    questions."""
    audit(
        store,
        action="reroute_deferred",
        item_id=None,
        related_id=person_id,
        actor=actor,
        now=team.now(),
    )
    rerouted.deferred = True


def _renotify_contested(
    store: Store, item_ids: Sequence[str], team: IngestContext, actor: str
) -> None:
    """After the batch: for each item still contested, a `contested` notice to the topic
    owner routing finds in `team` (`notify_contested_owner`), each in its own batch that
    reads the item again; an item erased or no longer contested is skipped. A
    `HivewiseError` is audited `contested_notice_deferred`, with the item's id and outside
    any batch, and never raised, since the erasure has committed. The item stays contested,
    as `kb status` shows."""
    for item_id in item_ids:
        try:
            with store.batch():
                item = store.get(item_id, INGEST_READER)
                if item is not None and item.status is Status.CONTESTED:
                    notify_contested_owner(store, item, context=team, actor=actor)
        except HivewiseError:
            audit(
                store,
                action="contested_notice_deferred",
                item_id=item_id,
                related_id=None,
                actor=actor,
                now=team.now(),
            )


def _erase_person_records(store: Store, erasing: PersonPlan, done: _Erasing) -> None:
    """Step 4, inside the erasure's batch: the person's own records, in this order.

    1. Each vote of `erasing.votes` still stored is deleted; then each item that lost one
       and still has a row has its trust recomputed from its remaining votes. Its status is
       not changed: a contested item stays contested.
    2. Each of their tokens not yet revoked is revoked at the context's now.
    3. The items their undismissed `contested` notices are about are noted, for
       `_renotify_contested` after the batch. Every notice to them is deleted, then each of
       their direct messages still PENDING, SENT or FAILED goes through `retire_message`: a
       `NOTICE` or `REVIEW_QUEUE` message addressed to them, and a `DISPUTE_THREAD` `ruled`
       message to them alone (decision 6: a group thread is the notifier's).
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
    done.contested = sorted(
        {
            notice.item_id
            for notice in store.list_notices(person_id)
            if notice.kind is NoticeKind.CONTESTED and notice.item_id is not None
        }
    )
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


# The report (spec Erasure > Who may erase): what the runner may see of what was erased.

_NOT_THE_ERASER = "not the eraser or an admin"

# The audit actions that erase an id, whose actor or on_behalf_of may read its messages later.
_ERASURE_ACTIONS = frozenset(
    {"forget", "forget_merged", "retract", "retract_merged", "delete_item", "discard_candidate"}
)

# The source types whose copies live where Hivewise does not own them: a member's session
# browser and agent memory, and a team source's meetings or Slack.
_NOT_OWNED_TYPES = frozenset({SESSION_SOURCE, MEMORY_SOURCE, *TEAM_SOURCE_TYPES})

# The names a stored ref may start with, `<name>:<the transport's own ref>`: the server's
# transports (`SlackTransport.name`, `EmailTransport.name`, which core cannot import; pinned
# against their source by the report's tests) and a kept reply's. Any other text before a
# ref's first `:`, such as an unchained Slack ref's channel id, is location metadata, never a
# transport name.
TRANSPORT_NAMES = frozenset({KEPT_REPLY_TRANSPORT, "email"})

# Neither an id nor a recipient: a later read names nothing to read.
_NOTHING_NAMED = "erasure_status takes item ids or a recipient"

ItemHow = Literal["forgotten", "declined", "discarded"]


def readable_ids(store: Store, ids: Sequence[str], reader: Reader) -> list[str]:
    """The ids, in order, whose rows `store.get(id, reader)` returns: the one filter a
    report's id lists and counts pass through, so the store's scope filter decides them."""
    return [each for each in ids if store.get(each, reader) is not None]


def merge_target(store: Store, item_id: str, reader: Reader) -> tuple[bool, str | None]:
    """(merged, merged_into) for an erasure of `item_id`, read before it runs, since neither
    report carries the target and the erasure removes the entry: whether the id has no row
    but a merged entry, and the item it was merged into when the reader reads that item,
    else None. An author who left the target's scope, or an admin, may erase an entry merged
    into a scope they do not read."""
    if store.get(item_id, INGEST_READER) is not None:
        return False, None
    found = store.merged_entry(item_id)
    if found is None:
        return False, None
    target_id = found[0]
    return True, target_id if store.get(target_id, reader) is not None else None


def withdrawal_summary(
    store: Store,
    report: WithdrawalReport,
    *,
    reader: Reader,
    merge: tuple[bool, str | None],
    tombstones: int,
    unlinked: int,
) -> WithdrawalSummary:
    """The answer to a withdrawal: `restored` lists, and `rechecked` and `deferred` count,
    only the ids whose rows the reader reads (`readable_ids`); every co-contributor notified
    reads the item's scope (`post_notice`), so their count names nothing the reader cannot
    see."""
    merged, merged_into = merge
    return WithdrawalSummary(
        item_id=report.item_id,
        merged=merged,
        merged_into=merged_into,
        tombstones=tombstones,
        unlinked=unlinked,
        restored=readable_ids(store, report.restored, reader),
        rechecked=len(readable_ids(store, report.rechecked, reader)),
        notified=len(report.notified),
        deferred=len(readable_ids(store, report.deferred, reader)),
    )


def _citation_source(source: Source) -> CitationSource:
    """The source with each text one safe line."""
    return CitationSource(
        type=one_line_safe(source.type),
        link=one_line_safe(source.link),
        excerpt=None if source.excerpt is None else one_line_safe(source.excerpt),
        captured_at=source.captured_at,
    )


def _co_contributors(item: Item, persons: Mapping[str, Person]) -> tuple[list[str], int]:
    """(names, count): the display names of the item's distinct co-contributors, each once
    and in order, and how many there are, named or not.

    A co-contributor is the author of a merged entry (by person id when linked, by
    normalised name when not), then each corroborator with no entry, named when `persons`
    holds them. The item's own author is none, as `_co_contributor_notices` has it: an entry
    or corroborator whose person id is the author's when that is set, and an unlinked entry
    whose normalised name is the author's.
    """
    author = item.core.author
    author_name = normalise_claim(author.display_name)

    def own(entry_author: Author) -> bool:
        if author.person_id is not None and entry_author.person_id == author.person_id:
            return True
        return (
            entry_author.person_id is None
            and normalise_claim(entry_author.display_name) == author_name
        )

    found: dict[tuple[str, str], str | None] = {}
    for entry in item.merged_sources:
        if own(entry.author):
            continue
        linked = entry.author.person_id
        key = ("person", linked) if linked else ("name", normalise_claim(entry.author.display_name))
        found.setdefault(key, entry.author.display_name)
    with_entry = {entry.author.person_id for entry in item.merged_sources}
    for corroboration in item.corroborated_by:
        person_id = corroboration.person_id
        if person_id in with_entry or person_id == author.person_id:
            continue
        person = persons.get(person_id)
        found.setdefault(("person", person_id), None if person is None else person.display_name)
    names = [one_line_safe(name) for name in found.values() if name is not None]
    return names, len(found)


def item_view(
    item: Item,
    *,
    how: ItemHow,
    readable: bool,
    own_queue: bool,
    persons: Mapping[str, Person],
) -> ErasedItemView:
    """The view of one erased row. Shown when `readable` (the store's read for the runner,
    made before the erasure) and, for a candidate or expired row, `own_queue` too; shown,
    it carries the scope, the claim, the item's own sources and its co-contributors' names.
    Not shown, it is the id and the co-contributor count, `how` "erased" whatever was done,
    since `discarded` or `declined` would tell a non-reader the row's status."""
    names, count = _co_contributors(item, persons)
    shown = readable and (own_queue or item.status not in _UNKEPT)
    if not shown:
        return ErasedItemView(
            item_id=item.core.id, how="erased", shown=False, co_contributor_count=count
        )
    return ErasedItemView(
        item_id=item.core.id,
        how=how,
        shown=True,
        scope=one_line_safe(str(item.core.scope)),
        claim=one_line_safe(item.core.claim),
        sources=[_citation_source(source) for source in item.core.sources],
        co_contributors=names,
        co_contributor_count=count,
    )


def entry_view(target: Item, entries: Sequence[MergedSource], *, readable: bool) -> ErasedItemView:
    """The view of one merged item removed from `target`, `entries` being the target's
    entries with its id. Shown when `readable` (the store's read of the target for the
    runner, made before the erasure): the target's scope, each entry's own source in order,
    `merged_into` the target, and no claim. Not shown, the id alone, `how` "erased"."""
    item_id = entries[0].item_id
    if not readable:
        return ErasedItemView(item_id=item_id, how="erased", shown=False)
    return ErasedItemView(
        item_id=item_id,
        how="merged_entry",
        shown=True,
        scope=one_line_safe(str(target.core.scope)),
        merged_into=target.core.id,
        sources=[_citation_source(entry.source) for entry in entries],
    )


def in_own_queue(store: Store, item: Item, *, runner: str, context: IngestContext) -> bool:
    """Whether the row sits in the runner's own review queue, read now, in the context as
    given: a team-source row in its source's reviewers' queue (`reviews_candidate` over the
    sources the runner reviews), never in its speaker's, whoever its author names; any other
    row in its author's."""
    if is_team_source(item):
        reviewed = sources_reviewed_by(store, runner, configs=context.sources, graph=context.graph)
        return reviews_candidate(item, reviewed)
    return item.core.author.person_id == runner


def _message_line(message: OutboxMessage, reader: Reader) -> MessageLine:
    """The message as a report lists it: ids, its state and fixed words. `transport` is the
    text before the ref's first `:` only when it is one of `TRANSPORT_NAMES`, else None. The
    ref only of an UNDELETABLE row whose record names some scope and every scope in it the
    reader reads."""
    ref = message.transport_ref
    prefix, separator, _ = (ref or "").partition(":")
    transport = prefix if separator and prefix in TRANSPORT_NAMES else None
    scopes = message.named_scopes
    readable = bool(scopes) and all(reader.can_read(scope) for scope in scopes or ())
    shown = ref if message.state is MessageState.UNDELETABLE and readable else None
    return MessageLine(
        id=message.id,
        kind=message.kind,
        state=message.state,
        pending=message.state is MessageState.RECALL,
        transport=transport,
        ref=None if shown is None else one_line_safe(shown),
        error=None if message.error is None else one_line_safe(message.error),
    )


def message_lines(
    store: Store,
    *,
    reader: Reader,
    item_ids: Sequence[str] = (),
    recipient: str | None = None,
) -> list[MessageLine]:
    """Every message naming one of `item_ids`, and every one addressed to `recipient`, each
    once, in message order, as `reader` may see it (`MessageLine`)."""
    found: dict[str, OutboxMessage] = {}
    for item_id in dict.fromkeys(item_ids):
        for message in store.list_messages(names_item=item_id):
            found.setdefault(message.id, message)
    if recipient is not None:
        for message in store.list_messages(recipient=recipient):
            found.setdefault(message.id, message)
    return [_message_line(message, reader) for message in in_message_order(found.values())]


@dataclasses.dataclass(frozen=True)
class _Viewed:
    """One view as a report builds it: the view, the links of its not-owned sources (shown
    or not, for the hidden count), and what the erasure must have done for it to stand: a
    row's (how, item id), or an entry's ("entry", target id, merged item id)."""

    view: ErasedItemView
    unowned: list[str]
    erased_as: tuple[str, ...]


def _unowned(sources: Iterable[Source]) -> list[str]:
    """The links, each one safe line, of the sources whose copies live elsewhere."""
    return [one_line_safe(source.link) for source in sources if source.type in _NOT_OWNED_TYPES]


def _row_viewed(
    store: Store,
    item: Item,
    *,
    how: ItemHow,
    runner: str,
    reader: Reader,
    context: IngestContext,
    persons: Mapping[str, Person],
) -> _Viewed:
    """The view of a row, before it is erased: readable by the store's read for `reader`."""
    view = item_view(
        item,
        how=how,
        readable=store.get(item.core.id, reader) is not None,
        own_queue=in_own_queue(store, item, runner=runner, context=context),
        persons=persons,
    )
    return _Viewed(view, _unowned(item.core.sources), (how, item.core.id))


def _entry_viewed(
    store: Store, target: Item, entries: Sequence[MergedSource], reader: Reader
) -> _Viewed:
    """The view of a merged item, before it is erased: readable by the store's read of its
    target for `reader`."""
    readable = store.get(target.core.id, reader) is not None
    view = entry_view(target, entries, readable=readable)
    erased_as = ("entry", target.core.id, entries[0].item_id)
    return _Viewed(view, _unowned(entry.source for entry in entries), erased_as)


def _report(
    *,
    command: Literal["forget", "forget_everyone", "forget_person"],
    subject: str,
    summary: WithdrawalSummary | None,
    person: PersonRecordsView | None,
    viewed: Sequence[_Viewed],
    messages: list[MessageLine],
) -> ErasureReportView:
    """The report: the shown views in the order given, then every hidden one by item id.
    The order alone tells no one whether a hidden view was an authored row, a merged entry
    or a declined item; its `co_contributor_count`, which an id and counts may carry, can
    (an entry's is always 0), so the order hides those kinds from each other only among
    hidden views whose counts match."""
    shown = [each for each in viewed if each.view.shown]
    hidden = sorted((each for each in viewed if not each.view.shown), key=lambda e: e.view.item_id)
    return ErasureReportView(
        command=command,
        subject=subject,
        summary=summary,
        person=person,
        items=[each.view for each in [*shown, *hidden]],
        messages=messages,
        not_owned=list(dict.fromkeys(link for each in shown for link in each.unowned)),
        not_owned_hidden=sum(len(each.unowned) for each in hidden),
        surfaces=dict(ERASURE_SURFACES),
    )


def forget_reported(
    store: Store,
    item_id: str,
    *,
    person_id: str,
    everyone: bool,
    reader: Reader,
    context: IngestContext,
    actor: str,
) -> ErasureReportView:
    """`forget_item`, and its report as `reader` may see it.

    Before the erasure it reads the item, or its merged entries and their target, and the
    stored persons, and builds the view; then `forget_item`, whose authority check, audit
    and errors stand, so a refused runner gets nothing; then the summary
    (`withdrawal_summary`) and every message that named the id.
    """
    persons = {person.person_id: person for person in store.list_persons()}
    merge = merge_target(store, item_id, reader)
    viewed: list[_Viewed] = []
    item = store.get(item_id, INGEST_READER)
    if item is not None:
        viewed.append(
            _row_viewed(
                store,
                item,
                how="forgotten",
                runner=person_id,
                reader=reader,
                context=context,
                persons=persons,
            )
        )
    else:
        found = store.merged_entry(item_id)
        target = None if found is None else store.get(found[0], INGEST_READER)
        if target is not None:
            entries = [entry for entry in target.merged_sources if entry.item_id == item_id]
            viewed.append(_entry_viewed(store, target, entries, reader))
    erased, report = forget_item(
        store, item_id, person_id=person_id, everyone=everyone, context=context, actor=actor
    )
    summary = withdrawal_summary(
        store,
        report,
        reader=reader,
        merge=merge,
        tombstones=erased.tombstones,
        unlinked=erased.unlinked,
    )
    return _report(
        command="forget_everyone" if everyone else "forget",
        subject=item_id,
        summary=summary,
        person=None,
        viewed=viewed,
        messages=message_lines(store, reader=reader, item_ids=[item_id]),
    )


def forget_person_reported(
    store: Store,
    person_id: str,
    *,
    runner: str,
    reader: Reader,
    context: IngestContext,
    actor: str,
) -> ErasureReportView:
    """`forget_person`, and its report as `reader` may see it.

    `authorise_person_erasure` and the plan first; then, before the erasure, the view of
    every authored row (`discarded` for a candidate or expired one), every merged group by
    (target id, merged item id), and every held item their keys signed (`declined`). After
    `forget_person` runs on that plan, a view stands only when the result erased it as it
    was planned; every other id the result erased, `found_in_batch` included, gets an id-only
    view with no count. The person's records are counted, their ids filtered by
    `readable_ids`, and the messages are those naming any erased id or addressed to the
    person.
    """
    person = authorise_person_erasure(store, person_id, runner=runner, context=context, actor=actor)
    plan = resolve_person(store, person, sources=context.sources)
    persons = {each.person_id: each for each in store.list_persons()}
    before: list[_Viewed] = []
    for item in plan.authored:
        how: ItemHow = "discarded" if item.status in _UNKEPT else "forgotten"
        before.append(
            _row_viewed(
                store,
                item,
                how=how,
                runner=runner,
                reader=reader,
                context=context,
                persons=persons,
            )
        )
    groups = [*_groups(plan.merged).items(), *_groups(plan.merged_on_authored).items()]
    for (target_id, _), entries in groups:
        target = store.get(target_id, INGEST_READER)
        if target is not None:
            before.append(_entry_viewed(store, target, entries, reader))
    for item in plan.held_signed:
        before.append(
            _row_viewed(
                store,
                item,
                how="declined",
                runner=runner,
                reader=reader,
                context=context,
                persons=persons,
            )
        )

    done = forget_person(store, person_id, runner=runner, context=context, actor=actor, plan=plan)

    # What the result erased, each as a view must have planned it, with its id.
    erased_as: dict[tuple[str, ...], str] = {
        **{("forgotten", each): each for each in done.forgotten},
        **{("discarded", each): each for each in done.discarded},
        **{("declined", each): each for each in done.declined},
        **{
            ("entry", target_id, merged_id): merged_id
            for target_id, merged_id in [*done.unmerged, *done.merged_forgotten]
        },
    }
    standing = [each for each in before if each.erased_as in erased_as]
    planned = {each.erased_as for each in standing}
    viewed_ids = {each.view.item_id for each in standing}
    others = [
        *done.found_in_batch,
        *(item_id for key, item_id in erased_as.items() if key not in planned),
    ]
    for item_id in dict.fromkeys(others):
        if item_id not in viewed_ids:
            hidden = ErasedItemView(item_id=item_id, how="erased", shown=False)
            standing.append(_Viewed(hidden, [], ("erased", item_id)))
            viewed_ids.add(item_id)
    disputes = [store.get_dispute(dispute_id) for dispute_id in done.disputes_rerouted]
    records = PersonRecordsView(
        tombstones=done.tombstones,
        restored=readable_ids(store, done.restored, reader),
        rechecked=len(readable_ids(store, done.rechecked, reader)),
        deferred=len(readable_ids(store, done.deferred, reader)),
        notified=len(done.notified),
        keys=len(done.keys),
        tokens=len(done.tokens),
        votes=done.votes,
        notices=done.notices,
        questions_rerouted=len(readable_ids(store, done.questions_rerouted, reader)),
        disputes_rerouted=sum(
            1 for dispute in disputes if dispute is not None and reader.can_read(dispute.scope)
        ),
        sources_owned=[one_line_safe(name) for name in done.sources_owned],
        reroute_deferred=done.reroute_deferred,
    )
    messages = message_lines(
        store,
        reader=reader,
        item_ids=list(dict.fromkeys(erased_as.values())),
        recipient=person_id,
    )
    return _report(
        command="forget_person",
        subject=person_id,
        summary=None,
        person=records,
        viewed=standing,
        messages=messages,
    )


def erasure_status(
    store: Store,
    *,
    item_ids: Sequence[str] = (),
    recipient: str | None = None,
    person_id: str,
    reader: Reader,
    context: IngestContext,
    actor: str,
) -> list[MessageLine]:
    """The messages of an erasure, read again later (decision 11): those naming `item_ids`
    and those addressed to `recipient`, as `reader` may see them (`message_lines`).

    For `item_ids` the runner is an admin of `context.graph`, or, for every id, the actor or
    `on_behalf_of` of an audit row of that id that erased it (`_ERASURE_ACTIONS`). For
    `recipient`, an admin alone, since the person erased can no longer sign in. Anyone else
    gets `NotAuthorised`, audited `refused_erasure_status` with no item id, outside any
    batch; an id no one erased answers the same. A call naming neither ids nor a recipient
    is a caller's error, `ValueError`, raised before any check or read.
    """
    if not item_ids and recipient is None:
        raise ValueError(_NOTHING_NAMED)
    admin = context.graph.is_admin(person_id)
    allowed = admin or (
        recipient is None and all(_erased_by(store, item_id, person_id) for item_id in item_ids)
    )
    if not allowed:
        audit(
            store,
            action="refused_erasure_status",
            item_id=None,
            actor=actor,
            now=context.now(),
        )
        raise NotAuthorised(_NOT_THE_ERASER)
    return message_lines(store, reader=reader, item_ids=item_ids, recipient=recipient)


def _erased_by(store: Store, item_id: str, person_id: str) -> bool:
    """Whether an audit row erased the id with the person as its actor or on whose behalf."""
    return any(
        event.action in _ERASURE_ACTIONS and person_id in (event.actor, event.on_behalf_of)
        for event in store.query_audit(item_id=item_id)
    )
