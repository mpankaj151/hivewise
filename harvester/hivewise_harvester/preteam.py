"""`kb import --pre-team`: a member's pre-team local items reach the team (decision 11).

What a member wrote while their install was solo is live in their own local store, approved
by the `[solo]` person of that time and never signed for the team. Each such live knowledge
item goes back to the member's review queue as an unapproved candidate under its own id,
authored by the `[solo]` person now, and its local row is deleted without a tombstone. The
member's approval then signs it with the device key, `queue_sink` queues it and `kb push`
carries it, as with any candidate of theirs.

A ruling, a `kb_add` candidate's item, a team source's item, an item with a source type no
member push may carry, and an item a local tombstone blocks, as stored or as rewritten, stay
on this machine as they are.
"""

from __future__ import annotations

from pydantic import BaseModel

from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import is_kb_add, is_kb_rule, is_team_source, tombstoned
from hivewise_core.privacy.pipeline import MEMBER_SOURCE_TYPES, PIPELINE_FLAGS
from hivewise_core.schema import KNOWLEDGE_KINDS, LIVE_STATUSES, Item, Scope, Status
from hivewise_harvester.push import team_mode
from hivewise_harvester.solo import Solo

NEEDS_TEAM = "kb import --pre-team needs [team] server_url and a local store"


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

    ConfigError unless the install is in team mode on its own local store.
    """
    if not team_mode(solo) or solo.on_team_store:
        raise ConfigError(NEEDS_TEAM)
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
    return tombstoned(solo.store, item) or tombstoned(solo.store, candidate)
