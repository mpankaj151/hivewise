"""The models `kb server`'s routes answer in and the member CLI reads them as: one definition
both sides import, so a field the server adds or renames fails the CLI's validation rather
than vanishing from its output.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from hivewise_core.records import MessageKind, MessageState, TombstoneKind
from hivewise_core.schema import Status
from hivewise_core.serving import Citation, CitationSource


class DisputeMember(BaseModel):
    """One member of a dispute as a reader of its scope sees it: its citation, None when the
    member has no row (forgotten through `store.forget`, which leaves the dispute naming it),
    and whether its valid-from date was stated."""

    id: str
    citation: Citation | None
    valid_from_explicit: bool = False


class DisputeView(BaseModel):
    """An open dispute as GET /v1/disputes lists it: its scope, its stored owner (None when no
    one is eligible) and its members in the dispute's order."""

    id: str
    scope: str
    owner: str | None
    members: list[DisputeMember]


class QuestionView(BaseModel):
    """An open question a person asked or is assigned, as their reader sees it.

    `question` is its citation; `proposals` cite each proposed answer the reader reads that
    is still live, in proposal order; `confirmable` holds the ids among those the person may
    confirm now (the asker at once, the assigned expert once the escalation window has
    passed since the proposal)."""

    question: Citation
    asked_by: str
    assigned_expert: str | None
    duplicate_of: str | None
    proposals: list[Citation]
    confirmable: list[str]


class QuestionCounts(BaseModel):
    """A person's open questions, counted over what `questions_for` shows them: those they
    asked, those they are the expert on and did not ask, and those with a proposal they may
    confirm now."""

    asked: int = 0
    assigned: int = 0
    proposals: int = 0


class WithdrawalSummary(BaseModel):
    """What one forget or retract did, as POST /v1/items/{item_id}/forget and /retract answer
    it: ids and counts only.

    `merged` is true for an id with no row erased from the item it was merged into, which
    `merged_into` names only when the caller reads that item. `restored` lists, and
    `rechecked` and `deferred` count, only the ids whose rows the caller reads. `notified`
    counts every co-contributor sent a notice, each of whom reads the item's scope."""

    item_id: str
    merged: bool
    merged_into: str | None
    tombstones: int
    unlinked: int
    restored: list[str]
    rechecked: int
    notified: int
    deferred: int


# What each surface of the spec's Erasure table is, after an erasure. M5b adds two.
ERASURE_SURFACES: dict[str, str] = {
    "store_rows_and_indexes": "removed",
    "audit_log": "kept_ids_only",
    "notifier_messages": "see_messages",
    "slack_replies": "see_messages",
    "member_copies": "removed_on_next_sync",
    "erased_persons_machines": "kept_until_deleted_there",
    "sources_not_owned": "listed",
    "needs_review_and_cursors": "not_searched",
    "model_providers": "out_of_reach",
    "copies_taken_elsewhere": "out_of_reach",
    # The plain-file export: the next regeneration swaps in a tree without the erased item.
    "derived_exports": "regenerated_on_next_export",
    # The git store: history is rewritten after every batch that removes something.
    "git_history": "rewritten_every_clone_must_reclone",
}


class ErasedItemView(BaseModel):
    """One row, merged entry or queue row an erasure removed, as its runner may see it.
    `shown` False means id and counts only: `how` is "erased", `scope`, `claim` and
    `merged_into` are None and `sources` and `co_contributors` empty. Every text is one
    safe line."""

    item_id: str
    how: Literal["forgotten", "merged_entry", "declined", "discarded", "erased"]
    shown: bool
    scope: str | None = None
    claim: str | None = None
    merged_into: str | None = None
    sources: list[CitationSource] = []
    co_contributors: list[str] = []  # display names
    co_contributor_count: int = 0


class MessageLine(BaseModel):
    """One outbox row that carried an erased item or was addressed to an erased person:
    ids, a state and fixed words only. `pending` is a RECALL row the worker has yet to
    delete; `ref` is set only for an UNDELETABLE row that has one, to delete by hand, and
    only when the row's `named_scopes` is neither None nor empty and the runner's reader
    reads every scope in it (rulings R3-1 and R4-1); otherwise None, for an admin too."""

    id: str
    kind: MessageKind
    state: MessageState
    pending: bool
    transport: str | None
    ref: str | None
    error: str | None


class PersonRecordsView(BaseModel):
    """A person's erasure beyond their items: counts, and ids the runner reads.
    `rechecked` and `deferred` count only ids the runner reads, as `withdrawal_summary`
    does; `questions_rerouted` counts only questions `store.get(id, reader)` returns, and
    `disputes_rerouted` only disputes whose `get_dispute(id).scope` the reader reads."""

    tombstones: int
    restored: list[str]
    rechecked: int
    deferred: int
    notified: int
    keys: int
    tokens: int
    votes: int
    notices: int
    questions_rerouted: int
    disputes_rerouted: int
    sources_owned: list[str]
    reroute_deferred: bool


class ErasureReportView(BaseModel):
    """What one `kb forget` or `kb forget --person` did, as its runner may see it (spec
    Erasure > Who may erase). Never stored: it exists in the command's output only."""

    command: Literal["forget", "forget_everyone", "forget_person"]
    subject: str  # the item id, or the person id
    summary: WithdrawalSummary | None  # an item's forget; None for a person's
    person: PersonRecordsView | None  # a person's; None for an item's
    items: list[ErasedItemView]
    messages: list[MessageLine]
    not_owned: list[str]  # source links of shown items, each one safe line
    not_owned_hidden: int  # such sources on items not shown
    surfaces: dict[str, str]  # ERASURE_SURFACES


class HeldView(BaseModel):
    """GET /v1/review/held: the held items the caller's keys signed that the caller reads,
    by id, and, for an admin only, the held items they read that no key's person can settle
    (`orphaned_held`), which only an admin may decline; empty for anyone else."""

    held: list[Citation]
    orphaned: list[Citation]


class HeldOutcome(BaseModel):
    """What one re-approval or decline of a held item did, as POST
    /v1/review/held/{item_id}/reapprove and /decline answer it.

    A re-approval that failed its checks declines the item instead: `outcome` "declined"
    with its `reason`. `status` is the re-approved item's status after its re-check, None
    for a decline. `notified` counts every co-contributor sent a notice, each of whom reads
    the item's scope; `deferred` counts only the deferred re-checks whose rows the caller
    reads."""

    item_id: str
    outcome: Literal["reapproved", "declined"]
    status: Status | None
    reason: str | None
    notified: int
    deferred: int


class FlaggedNote(BaseModel):
    """A feedback vote whose note the screen flagged, on a live item the caller reads, as GET
    /v1/review/notes lists it: the note as stored, redacted when the vote was cast."""

    item_id: str
    principal_id: str
    value: Literal["helpful", "wrong"]
    note: str | None


class QueueCounts(BaseModel):
    """The caller's own review queue on the server, as GET /v1/status counts it: the
    documents and candidates in their reviewable queue (their kb_add candidates, the flagged
    questions they review and the candidates of the team sources they review), the flagged
    ones among those, and their expired documents, counted as the local `kb status` counts
    them."""

    documents: int
    candidates: int
    flagged: int
    expired: int


class OutboxCounts(BaseModel):
    """The notifier's outbox as an admin's GET /v1/status counts it: the messages waiting to
    be sent, those that failed for good, and those sent that could not be deleted; and
    `errors`, how many messages hold each error (`RecipientUnreachable:slack:no_address`),
    a type and a fixed word, never a message's text (final review I-2)."""

    pending: int = 0
    failed: int = 0
    undeletable: int = 0
    errors: dict[str, int] = Field(default_factory=dict)


class TeamStatus(BaseModel):
    """GET /v1/status: the team store as the signed-in person reads it.

    `counts` counts only the rows in scopes the caller reads, and no candidate or expired
    row, which is someone's private review queue; the caller's own is `queue`. The disputes
    without an owner are the readable open ones; `flagged_notes`, `notices` and `held` count
    what the caller's own review, notices and held lists hold. `questions` counts what
    `kb questions` shows the caller. `contested_unlisted`, `held_orphaned` and
    `questions_without_expert` (the readable open questions no eligible expert holds) are an
    admin's lists, empty for anyone else. `sources` is each team source the caller owns,
    is the delegate of, or as an admin sees (GET /v1/sources); `outbox` is an admin's
    counts, all zero for anyone else."""

    person_id: str
    counts: dict[str, int]
    queue: QueueCounts
    disputes_without_owner: list[str]
    contested_unlisted: list[str]
    flagged_notes: int
    notices: int
    held: int
    held_orphaned: list[str]
    questions: QuestionCounts = Field(default_factory=QuestionCounts)
    questions_without_expert: list[str] = Field(default_factory=list)
    sources: list[SourceStatus] = Field(default_factory=list)
    outbox: OutboxCounts = Field(default_factory=OutboxCounts)


class TombstoneEntry(BaseModel):
    """One forgotten or retracted item a member's machine may hold a copy of: its id, the
    kind of its earliest stone and when that stone was written. Never a keyed hash."""

    item_id: str
    kind: TombstoneKind
    time: AwareDatetime


class TombstonePage(BaseModel):
    """GET /v1/tombstones: the stones written from `since` up to `until` (exclusive) whose
    ids the caller's own audit rows record a copy of, one entry per id, by time. The next
    sync asks from `until`."""

    tombstones: list[TombstoneEntry]
    until: AwareDatetime


# `SourceStatus.connector` of a source no config names, and of one whose config names another
# owner, as its stored owner sees it.
REMOVED_CONNECTOR = "(removed)"
REPLACED_CONNECTOR = "(owner replaced)"


class SourceStatus(BaseModel):
    """A team source as GET /v1/sources shows it to its owner, its delegate or an admin.

    `options` and `excerpts` are the config's, so the owner sees what the digest covers;
    `digest` is that of the config now, the one an opt-in must name. `ready` is why the
    source may not send its text to a model now (`source_ready`), None when it may.
    `documents_waiting` and `candidates_waiting` count its candidates of the stored opt-in's
    scope that the caller reads (not tied to who reviews them: an admin counts them too), and
    `needs_review` the chunks of its current scope the caller reads. `spend`,
    `dropped_chunks` and `flagged_chunks` are its runs' totals, for `kb status`'s spend and
    health; `last_ignored` and `last_retrying` are its last run's (`SourceState`). A source
    no config names any more has `connector` "(removed)", no digest, and nothing waiting:
    its owner's only act is the opt-out. So has one whose config names
    another owner, as the owner its stored state names sees it, with `connector`
    "(owner replaced)" and `ready` "owner_replaced"."""

    name: str
    scope: str
    connector: str
    owner: str
    delegate: str | None
    options: dict[str, str] = Field(default_factory=dict)
    excerpts: bool = True
    digest: str
    opted_in: bool
    ready: str | None
    paused: str | None
    last_ok: AwareDatetime | None
    next_run: AwareDatetime | None
    documents_waiting: int
    candidates_waiting: int
    spend: dict[str, int] = Field(default_factory=dict)
    needs_review: int = 0
    dropped_chunks: int = 0
    flagged_chunks: int = 0
    last_ignored: int = 0
    last_retrying: int = 0
