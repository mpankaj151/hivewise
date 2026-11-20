"""The per-document review queue over harvested candidates.

It lives in core so `kb review` and the team server share it; `hivewise_harvester.review` is
this module under its old name.

`queue` groups a reviewer's candidates by the document they came from (`sources[0].link`),
oldest document first. A reviewer's pool is their own candidates, and, given
`harvester_ids`, every candidate whose author's harvester id is one of them, kept to the
scopes the reviewer's `reader` reads when one is given: that is how a flagged `kb_ask`
question reaches its reviewer, and only the server's expiry sweep passes no reader. A
target names what to act on: an exact item id, else a document key, else a document link;
an item id stands for a document holding that item alone.

`queue`, `accept` and `reject` take `only`, a test each candidate must pass to be in the
queue at all: `accept` and `reject` resolve their targets against that queue, so a candidate
`only` refuses is never approved, written or discarded, and a target naming only it is
answered as an absent one is. The server passes it to review just the `kb_add` candidates
whose scope the reviewer reads. `expired_documents`, `find_document`'s expired lookup and
`requeue` take it too, for the expired items: on the team store the CLI passes
`team.mine_here`, as the server passes `mine`, so an operator sees and revives only their
own expired items and the expired flagged questions they review, not the other members'
in the scopes they read, nor their own question someone else reviews. Off the team store
the CLI passes none. The server also passes `expired_documents` and `requeue` the
harvester ids of its queue (the flagged questions' and each team source's the reviewer
reviews), so every expired item of those is found through `Store.list_expired`, not only
those a capped search page holds.
`expire_candidates` takes it as well: the server's sweep passes `is_kb_add` (and, over
their harvester ids, `is_kb_ask` and `is_team_source`), the CLI none.

`accept` approves every unapproved candidate a target names, except an injection-suspect
one unless `include_flagged`, then writes the document's approved candidates through
`ingest`, one at a time. That includes candidates approved earlier whose write never
happened (`pending_write`): their approval was the human's decision, so they are written
without `include_flagged`. An unapproved candidate is never written. Given a sink instead,
a team-mode member's push queue, `accept` hands it each document's approved, signed
candidates, and the team server ingests them when `kb push` sends them; a question
(`is_kb_ask`) is never pushed, since a push refuses the kind, and is written through
`ingest` where it is stored.

With a signer, every item `accept` writes, freshly approved and pending write alike, is
signed with the device key first, so the signature covers the core as approved. A candidate
the MCP `kb_add` tool queued (its author's harvester id is `KB_ADD_HARVESTER_ID`), and a
question (`is_kb_ask`), is written unsigned whatever the signer: ingest verifies it by its
approval. Ingest's step 1 rejects anything else unsigned, unless the context is
server-side.

A team source's candidate, approved or not, is first checked against its source's opt-in
(`source_consent`, with the context's `sources` and `models`): while the opt-in does not
stand its id is reported in `not_current`, and it is neither approved nor written, so it
stays queued for an accept after a fresh opt-in.

When the classify budget runs out, `accept` stops writing and says so in `stopped`. It
still approves what later targets name, so the candidate in flight and every one after it
stay pending write, and the next accept that names them writes them.

A candidate that waits longer than the expiry window without approval moves to EXPIRED.
It waits from when it was made, the time in its ULID id, or from its latest requeue when
that is later, so a requeued candidate is not expired again on the next run. No other
state change restarts the wait.

`held` lists the items a person's compromised key signed and `kb key revoke` held, for that
person to re-approve or decline.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import AwareDatetime, BaseModel, Field
from ulid import ULID

from hivewise_core.connectors import document_key
from hivewise_core.errors import BudgetExhausted, CandidateError, NotFound
from hivewise_core.ingest import WriteResult, check_person_input, ingest
from hivewise_core.ingest_context import IngestContext, is_kb_add, is_kb_ask, source_name
from hivewise_core.keys import sign_items
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.privacy.redact import redact_text
from hivewise_core.records import KeyRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Item, Kind, SignedCore, Status
from hivewise_core.sources import source_consent
from hivewise_core.store import SEARCH_MAX, Reader, SearchQuery, Store

# Why `edit` refuses a question (ruling F-1), whichever field it names.
QUESTION_NOT_EDITED = "a question cannot be edited; reject it and ask again"


class QueueDocument(BaseModel):
    key: str
    link: str
    source_type: str
    items: list[Item]
    flagged: list[str]  # ids carrying injection_suspect
    pending_write: list[str]  # ids already approved but not written
    oldest: AwareDatetime


class AcceptReport(BaseModel):
    written: list[WriteResult] = Field(default_factory=list)
    skipped_flagged: list[str] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)
    # Team-source candidates whose source's opt-in no longer stands: kept, unapproved
    not_current: list[str] = Field(default_factory=list)
    stopped: str | None = None  # "budget:classify" when writing stopped on the classify budget


def candidate_created_at(item: Item) -> datetime:
    """When the candidate was made: the millisecond time in its ULID id, in UTC."""
    return ULID.from_str(item.core.id).datetime


def _documents(items: Iterable[Item]) -> list[QueueDocument]:
    by_link: dict[str, list[Item]] = {}
    for item in items:
        by_link.setdefault(item.core.sources[0].link, []).append(item)
    documents = []
    for link, members in by_link.items():
        members.sort(key=lambda each: each.core.id)
        documents.append(
            QueueDocument(
                key=document_key(link),
                link=link,
                source_type=members[0].core.sources[0].type,
                items=members,
                flagged=[i.core.id for i in members if INJECTION_SUSPECT in i.flags],
                pending_write=[i.core.id for i in members if i.core.approval is not None],
                oldest=min(candidate_created_at(i) for i in members),
            )
        )
    documents.sort(key=lambda doc: (doc.oldest, doc.key))
    return documents


def _queued(
    store: Store,
    reviewer: str | None,
    only: Callable[[Item], bool] | None,
    *,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> list[Item]:
    """The candidates `store.list_candidates` gives the reviewer, `harvester_ids` and
    `reader`, those that pass `only`; all of them without it."""
    candidates = store.list_candidates(reviewer, harvester_ids=harvester_ids, reader=reader)
    return candidates if only is None else [item for item in candidates if only(item)]


def queue(
    store: Store,
    *,
    reviewer: str | None,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> list[QueueDocument]:
    """The candidates in the reviewer's pool that pass `only`, one entry per document,
    oldest document first.

    The pool is the reviewer's own candidates (none for a None reviewer) and those whose
    author's harvester id is in `harvester_ids`, the latter kept to the scopes `reader`
    reads when one is given (`Store.list_candidates`).
    """
    return _documents(_queued(store, reviewer, only, harvester_ids=harvester_ids, reader=reader))


def resolve(documents: Sequence[QueueDocument], target: str) -> QueueDocument | None:
    """What `target` names among `documents`: an item id, else a document key, else a link."""
    for document in documents:
        for item in document.items:
            if item.core.id == target:
                return _documents([item])[0]
    by_key = next((document for document in documents if document.key == target), None)
    return by_key or next((document for document in documents if document.link == target), None)


def expire_candidates(
    store: Store,
    *,
    reviewer: str | None,
    now: datetime,
    window: timedelta,
    actor: str,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> list[str]:
    """Move each unapproved candidate in the reviewer's pool (see `queue`) that passes `only`
    and has waited longer than `window` to EXPIRED. The server passes `is_kb_add`, so it
    never expires a candidate the CLI harvested onto the team store; the CLI passes none.

    An approved candidate is pending write and never expires. The ids moved, in id order.
    """
    cutoff = now - window
    expired = []
    for item in _queued(store, reviewer, only, harvester_ids=harvester_ids, reader=reader):
        item_id = item.core.id
        if item.core.approval is not None or candidate_created_at(item) >= cutoff:
            continue
        changes = store.query_audit(item_id=item_id, since=cutoff)
        if any(event.action == "requeue" for event in changes):
            continue  # requeued within the window
        store.update_state(item_id, status=Status.EXPIRED, actor=actor)
        expired.append(item_id)
    return expired


def expired_documents(
    store: Store,
    *,
    reader: Reader,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
) -> list[QueueDocument]:
    """The expired items `reader` can read that pass `only`, grouped like the queue.

    With `harvester_ids`, every expired item of those harvester ids in a scope `reader`
    reads (`Store.list_expired`, the scope filter in its query) joins the search hits,
    merged by id, so no capped search page leaves one out.
    """
    hits = store.search(SearchQuery(statuses={Status.EXPIRED}, k=SEARCH_MAX), reader)
    found = {hit.item.core.id: hit.item for hit in hits}
    if harvester_ids:
        for item in store.list_expired(harvester_ids, reader=reader):
            found.setdefault(item.core.id, item)
    return _documents(item for item in found.values() if only is None or only(item))


def held(store: Store, *, person_id: str, reader: Reader) -> list[Item]:
    """The held items `reader` can read that one of the person's keys signed, by id: those
    a compromised key signed, waiting for that key's person to re-approve or decline."""
    keys = {key.key_id for key in store.list_keys(person_id)}
    hits = store.search(SearchQuery(statuses={Status.HELD}, k=SEARCH_MAX), reader)
    signed = [hit.item for hit in hits if hit.item.signer_key_id in keys]
    return sorted(signed, key=lambda item: item.core.id)


def find_document(
    store: Store,
    target: str,
    *,
    reviewer: str,
    reader: Reader,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
    queue_only: Callable[[Item], bool] | None = None,
) -> QueueDocument:
    """What `target` names in the reviewer's queue, kept by `queue_only` and reaching the
    candidates of `harvester_ids` through `reader`, else among the expired documents `only`
    passes (R37). The two filters differ because the two lookups keep different rows.

    Raises `NotFound` when it names neither.
    """
    queued = queue(
        store, reviewer=reviewer, only=queue_only, harvester_ids=harvester_ids, reader=reader
    )
    document = resolve(queued, target)
    if document is None:
        document = resolve(expired_documents(store, reader=reader, only=only), target)
    if document is None:
        raise NotFound(target)
    return document


def requeue(
    store: Store,
    target: str,
    *,
    reader: Reader,
    actor: str,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
) -> list[str]:
    """Move every expired item `target` names among those `only` passes back to CANDIDATE;
    the ids moved. The expired items are `expired_documents`' with `harvester_ids`.

    Raises `NotFound` when no such expired item matches: an item `only` refuses is answered
    as an absent one is.
    """
    expired = expired_documents(store, reader=reader, only=only, harvester_ids=harvester_ids)
    document = resolve(expired, target)
    if document is None:
        raise NotFound(target)
    ids = [item.core.id for item in document.items]
    for item_id in ids:
        store.update_state(item_id, status=Status.CANDIDATE, audit_action="requeue", actor=actor)
    return ids


def accept(
    store: Store,
    targets: Sequence[str],
    *,
    reviewer: str,
    approver: str,
    actor: str,
    include_flagged: bool,
    context: IngestContext,
    signer: tuple[Ed25519PrivateKey, KeyRecord] | None = None,
    only: Callable[[Item], bool] | None = None,
    sink: Callable[[Sequence[Item]], list[WriteResult]] | None = None,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> AcceptReport:
    """Approve and write what each target names in the queue `only` keeps through `ingest`
    with `context`; see the module docstring.

    A target that names nothing in that queue is listed in `not_found`, and a team source's
    candidate whose opt-in no longer stands in `not_current`. An item named twice,
    by a document and by its id, is handled once. A spent classify budget
    (`context.classifier.budget`) sets `stopped`; any other failure while writing raises.
    Either way the approved candidates not yet written stay pending write, to be retried by
    the next accept. An ingest rejection is reported in `written`.

    The queue is the reviewer's pool (see `queue`), reaching the candidates of
    `harvester_ids` through `reader`.

    With a `sink` (a team-mode member's push queue), each document's signed, approved items
    go to the sink, in one call, instead of to `ingest`, and its results extend `written`,
    except a question (`is_kb_ask`): it is approved where it is stored and never pushed, so
    it is written through `ingest` with `context` as without a sink. The sink never sets
    `stopped`; a question written beside it may. A document with nothing approved for the
    sink is not sent to it.
    """
    documents = queue(
        store, reviewer=reviewer, only=only, harvester_ids=harvester_ids, reader=reader
    )
    report = AcceptReport()
    seen: set[str] = set()
    for target in targets:
        document = resolve(documents, target)
        if document is None:
            report.not_found.append(target)
            continue
        approved: list[Item] = []
        for item in document.items:
            if item.core.id in seen:
                continue
            seen.add(item.core.id)
            if not _consented(store, item, context):
                report.not_current.append(item.core.id)
            elif item.core.approval is not None:
                approved.append(item)
            elif INJECTION_SUSPECT in item.flags and not include_flagged:
                report.skipped_flagged.append(item.core.id)
            else:
                approved.append(store.approve(item.core.id, approver))
        if sink is not None:
            signed = _signed(approved, signer)
            questions = [item for item in signed if is_kb_ask(item)]
            pushed = [item for item in signed if not is_kb_ask(item)]
            if questions and report.stopped is None:
                _write(store, questions, report, actor=actor, context=context)
            if pushed:
                report.written.extend(sink(pushed))
        elif report.stopped is None:
            _write(store, _signed(approved, signer), report, actor=actor, context=context)
    return report


def _consented(store: Store, item: Item, context: IngestContext) -> bool:
    """Whether the item may be approved and written: any item that is not a team source's,
    and a team source's only while its opt-in stands (`source_consent`)."""
    name = source_name(item)
    if name is None:
        return True
    reason = source_consent(
        store, name, configs=context.sources, models=context.models, graph=context.graph
    )
    return reason is None


def _signed(
    items: Sequence[Item], signer: tuple[Ed25519PrivateKey, KeyRecord] | None
) -> list[Item]:
    """`items`, each signed by `signer` when there is one, except a kb_add candidate and a
    question: ingest verifies each of those by its approval."""
    if signer is None:
        return list(items)
    return [
        item if is_kb_add(item) or is_kb_ask(item) else sign_items([item], *signer)[0]
        for item in items
    ]


def _write(
    store: Store,
    items: Sequence[Item],
    report: AcceptReport,
    *,
    actor: str,
    context: IngestContext,
) -> None:
    """Ingest each item in turn into `report` until the classify budget runs out.

    One item per call, so the report keeps every write made before the budget ran out.
    """
    for item in items:
        try:
            report.written.extend(ingest(store, [item], actor=actor, context=context))
        except BudgetExhausted as exc:
            report.stopped = f"budget:{exc.role}"
            return


def reject(
    store: Store,
    item_ids: Sequence[str],
    *,
    reviewer: str,
    actor: str,
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> list[str]:
    """Discard each candidate in the reviewer's pool (see `queue`) that passes `only`; the
    ids discarded. An id that is not a candidate in that queue is skipped, another person's
    or one `only` refuses as an absent one is."""
    pool = _queued(store, reviewer, only, harvester_ids=harvester_ids, reader=reader)
    queued = {item.core.id for item in pool}
    discarded = []
    for item_id in item_ids:
        if item_id not in queued:
            continue
        try:
            store.discard_candidate(item_id, actor=actor)
        except (NotFound, CandidateError):
            continue
        discarded.append(item_id)
    return discarded


def clean_topics(topics: Iterable[str], *, blocklist: Sequence[str]) -> list[str]:
    """Each topic a person typed as deterministic redaction with `blocklist` leaves it, as
    one safe line, since a reviewer's terminal prints it; a topic that cleans to nothing is
    dropped. Raises `RedactionError` when redaction fails."""
    cleaned = (one_line_safe(redact_text(topic, blocklist=blocklist).text) for topic in topics)
    return [topic for topic in cleaned if topic]


def edit(
    store: Store,
    item_id: str,
    *,
    reviewer: str,
    claim: str | None,
    kind: Kind | None,
    topics: Sequence[str] | None,
    blocklist: Sequence[str] = (),
    only: Callable[[Item], bool] | None = None,
    harvester_ids: Sequence[str] = (),
    reader: Reader | None = None,
) -> Item:
    """Rewrite an unapproved candidate in the reviewer's queue: its claim, kind or topics;
    None leaves a field as it is.

    A new claim is stored as deterministic redaction with `blocklist` leaves it, since the
    classify model and the embedder read it, and new topics are cleaned by `clean_topics`.
    The edited core is validated afresh. Raises `ValueError` for a refused claim or kind,
    `RedactionError` when redaction fails, before anything is read or written, `NotFound`
    for an id that is not a candidate in the reviewer's queue (another person's included),
    and `CandidateError` for an approved one and for any edit of a question (`is_kb_ask`;
    ruling F-1), before any store write: an edit would be audited as the asker, and the
    excerpt would keep the original text. Its reviewer rejects it, and the asker asks
    again. The queue is the reviewer's pool (see `queue`) kept by `only`.
    """
    check_person_input(claim=claim, kind=kind)
    if claim is not None:
        claim = redact_text(claim, blocklist=blocklist).text
    if topics is not None:
        topics = clean_topics(topics, blocklist=blocklist)
    pool = _queued(store, reviewer, only, harvester_ids=harvester_ids, reader=reader)
    item = next((c for c in pool if c.core.id == item_id), None)
    if item is None:
        raise NotFound(item_id)
    if is_kb_ask(item):
        raise CandidateError(QUESTION_NOT_EDITED)
    changes: dict[str, object] = {}
    if claim is not None:
        changes["claim"] = claim
    if kind is not None:
        changes["kind"] = kind
    if topics is not None:
        changes["topics"] = list(topics)
    core = SignedCore.model_validate(item.core.model_dump() | changes)
    return store.edit_candidate(item_id, core)
