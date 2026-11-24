"""`kb import --pre-team`: a member's pre-team local items reach the team (decision 11).

What a member wrote while their install was solo is live in their own local store, approved
by the `[solo]` person of that time and never signed for the team. Each such live knowledge
item goes back to the member's review queue as an unapproved candidate under its own id,
authored by the `[solo]` person now, and its local row is deleted without a tombstone. The
member's approval then signs it with the device key, `queue_sink` queues it and `kb push`
carries it, as with any candidate of theirs.

Only the member's own items move (ruling M5b-R10-1): those whose author's person id is the
`[solo]` person's pre-team id, the `person_id` `kb init` writes, or their id now. A store an
operator restored here may hold other people's items, and they are never re-authored as the
member's. A ruling, a `kb_add` candidate's item, a team source's item, an item with a source
type no member push may carry, another person's item, and an item a local tombstone blocks,
as stored or as rewritten, stay on this machine as they are.

A requeued item leaves every open dispute it is in, as a superseded or withdrawn item does
(`disputes.leave_open_disputes`, which may return the other member to active), and every
notice naming it is deleted, as a withdrawal deletes them; neither makes a model call.
"""

from __future__ import annotations

from pydantic import BaseModel

from hivewise_core.config import SoloConfig, build_classifier
from hivewise_core.disputes import leave_open_disputes
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import is_kb_add, is_kb_rule, is_team_source, tombstoned
from hivewise_core.privacy.pipeline import MEMBER_SOURCE_TYPES, PIPELINE_FLAGS
from hivewise_core.schema import KNOWLEDGE_KINDS, LIVE_STATUSES, Item, Scope, Status
from hivewise_harvester import team
from hivewise_harvester.push import team_mode
from hivewise_harvester.solo import Solo

NEEDS_TEAM = "kb import --pre-team needs [team] server_url and a local store"
# The `[solo]` person id `kb init` writes: the author of the items a solo install wrote,
# before `rewrite_solo_identity` made `[solo]` the person a team server minted.
PRE_TEAM_PERSON_ID: str = SoloConfig.model_fields["person_id"].default


class PreTeam(BaseModel):
    requeued: list[str]  # the ids put back for review, each under its own id
    kept: int  # the live knowledge items that stay on this machine as they are


def requeue_pre_team(solo: Solo) -> PreTeam:
    """Put every pre-team live knowledge item of the local store back into the `[solo]`
    person's review queue, in one batch; see the module docstring.

    Each candidate is the item's core with the `[solo]` author, with its approval removed,
    and with a scope that is its own author's person scope (`kb add`'s `person:solo` before
    `rewrite_solo_identity`) rewritten to `person:<solo.person_id>`, since the server refuses
    an approver who cannot read the scope; a team or org scope is kept. Only the item's
    pipeline flags are kept, and every other managed field is at its default, since the
    push route refuses an item whose managed fields are not. The item's links, merged
    entries and votes go with its row.

    Before its row is deleted, a requeued item leaves its open disputes and the notices
    naming it are deleted, all in the same batch.

    ConfigError unless the install is in team mode on its own local store.
    """
    if not team_mode(solo) or solo.on_team_store:
        raise ConfigError(NEEDS_TEAM)
    # Leaving a dispute classifies nothing, so the context has no spend to keep. Built before
    # the batch: graph_for writes the [solo] person.
    context = team.ingest_context(solo, build_classifier(solo.config))
    requeued: list[str] = []
    kept = 0
    with solo.store.batch():
        for item in solo.store.list_items(solo.reader, statuses=LIVE_STATUSES):
            if item.core.kind not in KNOWLEDGE_KINDS:
                continue
            candidate = _candidate(solo, item)
            if _stays(solo, item, candidate):
                kept += 1
                continue
            leave_open_disputes(solo.store, item.core.id, context=context, actor=solo.person_id)
            solo.store.delete_notices_for(item.core.id, actor=solo.person_id)
            solo.store.delete_item(item.core.id, actor=solo.person_id)
            solo.store.put_candidate(candidate)
            requeued.append(item.core.id)
    return PreTeam(requeued=requeued, kept=kept)


def _candidate(solo: Solo, item: Item) -> Item:
    """The item as the `[solo]` person's unapproved candidate, under its own id."""
    scope = item.core.scope
    if str(scope) == f"person:{item.core.author.person_id}":
        scope = Scope.parse(f"person:{solo.person_id}")
    core = item.core.model_copy(update={"author": solo.author, "scope": scope, "approval": None})
    return Item(core=core, status=Status.CANDIDATE, flags=sorted(set(item.flags) & PIPELINE_FLAGS))


def _stays(solo: Solo, item: Item, candidate: Item) -> bool:
    """Whether the item stays on this machine as it is."""
    if is_kb_rule(item) or is_kb_add(item) or is_team_source(item):
        return True
    if any(source.type not in MEMBER_SOURCE_TYPES for source in item.core.sources):
        return True
    if item.core.author.person_id not in (PRE_TEAM_PERSON_ID, solo.person_id):
        return True  # another person's (ruling M5b-R10-1)
    return tombstoned(solo.store, item) or tombstoned(solo.store, candidate)
