"""The solo install's team records: its one person, its scope graph, its owners file, the
ingest context built from them, and the adoption of an M2b store's disagreement pairs.

On a SQLite store the single person is the admin, and their record follows `[solo]`. On the
team store the persons are many people's, created and changed only by kb server (sign-in and
the admin API): the `[solo]` person is read there, never written. A git store with a remote
that already holds people is shared: there the `[solo]` person is created only by `kb store
join` (`unjoined`), and until then the clone writes nothing under them. A git store with a
remote that holds no person yet is the seeding machine's, and creates its `[solo]` person as
SQLite does.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import build_classifier
from hivewise_core.disputes import adopt_legacy_disagreements, legacy_disagreement_pairs
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import IngestContext, is_kb_ask, is_team_source
from hivewise_core.owners import OwnersFile
from hivewise_core.records import Dispute, Person
from hivewise_core.schema import Item
from hivewise_core.scopes import ScopeGraph
from hivewise_harvester.solo import NOT_A_TEAM_PERSON, Solo, store_blocked

OWNERS_FILENAME = "owners.toml"

NOT_A_STORE_PERSON = (
    "[solo] person_id is not a person of this shared git store; copy [solo] from the machine "
    "that seeded it, or run kb store join"
)


def unjoined(solo: Solo) -> bool:
    """Whether the install is a clone of a shared git store that its `[solo]` person has not
    joined: the store is not the team store, `[store] remote` is set, the store is not
    blocked, it holds no person with the `[solo]` person's id, and it holds some person.

    A store with a remote that holds no person yet is the seeding machine's, and a blocked
    store is never unjoined, so its way out stays as it was (ruling M5b2b-R8-1).
    """
    if solo.on_team_store or solo.config.store.remote is None:
        return False
    if store_blocked(solo.store):
        return False
    if solo.store.get_person(solo.person_id) is not None:
        return False
    return bool(solo.store.list_persons())


def ensure_person(solo: Solo, *, join: bool = False) -> Person:
    """The `[solo]` person's record, upserted to follow `[solo]`; the record as stored.

    On the team store it is the stored record, never created or changed (ConfigError when
    there is none, as open_solo raises). On a clone of a shared git store that the `[solo]`
    person has not joined (`unjoined`) it is ConfigError(NOT_A_STORE_PERSON), nothing
    written, unless `join`: `kb store join` creates the person there. Elsewhere (SQLite, a
    git store) a missing record is written as the admin, a member of the `[solo] scope`'s
    team or org. A stored one is rewritten only when its display name differs from
    `[solo]`'s or it lacks the scope's team or org: the display name is taken, the team
    added to the teams it keeps and the org set. Otherwise nothing is written. An erased
    `[solo]` id is re-created, and leaves the erased-persons set (ruling R10-2): the one
    caller of put_person that passes `recreate`.
    """
    person_id = solo.person_id
    display_name = solo.config.solo.display_name
    scope = solo.scope
    stored = solo.store.get_person(person_id)
    if solo.on_team_store:
        if stored is None:
            raise ConfigError(NOT_A_TEAM_PERSON)
        return stored
    if not join and unjoined(solo):
        raise ConfigError(NOT_A_STORE_PERSON)
    if stored is None:
        person = Person.build(
            person_id=person_id,
            display_name=display_name,
            teams=[scope.id] if scope.kind == "team" else [],
            org=scope.id if scope.kind == "org" else None,
            admin=True,
        )
    else:
        joins = scope.kind == "team" and scope.id not in stored.teams
        person = stored.replace(
            display_name=display_name,
            teams=[*stored.teams, scope.id] if joins else stored.teams,
            org=scope.id if scope.kind == "org" else stored.org,
        )
        if person == stored:
            return stored
    solo.store.put_person(person, actor=person.person_id, recreate=True)
    return person


def graph_for(solo: Solo) -> ScopeGraph:
    """The scope graph of the stored persons, after ensure_person.

    On SQLite the `[solo]` person also reads the `[solo] scope`, which need not be their own
    person scope: an M2b kb.toml may set `person_id` and `scope` independently. On the team
    store `[solo] scope` grants nothing: a person reads only what their memberships give.

    On a blocked git store (`store_blocked`) ensure_person is not called: the graph is built
    from what is stored, so a `[solo]` person erased there is missing from it (ruling
    M5b2b-R8-1). Nor on a clone the `[solo]` person has not joined (`unjoined`): the graph is
    built from what is stored, with no write: the `[solo]` person is no person in it, and
    reads only the `[solo] scope`.
    """
    if store_blocked(solo.store) or unjoined(solo):
        extra = {solo.person_id: [str(solo.scope)]}
        return ScopeGraph.from_persons(solo.store.list_persons(), extra=extra)
    person = ensure_person(solo)
    persons = solo.store.list_persons()
    if solo.on_team_store:
        return ScopeGraph.from_persons(persons)
    return ScopeGraph.from_persons(persons, extra={person.person_id: [str(solo.scope)]})


def owners_path(solo: Solo) -> Path:
    """owners.toml, beside kb.toml."""
    return solo.directory / OWNERS_FILENAME


def load_owners(solo: Solo) -> OwnersFile:
    """The owners file; an absent one lists no experts."""
    return OwnersFile.load(owners_path(solo))


def ingest_context(
    solo: Solo,
    classifier: ClassifyRole,
    *,
    server_side: bool = False,
    now: Callable[[], datetime] | None = None,
) -> IngestContext:
    """The context the solo install ingests with: `graph_for` (which upserts the `[solo]`
    person), the owners file, `[ingest]`, its contested threshold and source authorities
    included, and `[questions]`. `now` is the store's clock when given; the current time
    otherwise."""
    context = IngestContext(
        classifier=classifier,
        shortlist_k=solo.config.ingest.shortlist_k,
        graph=graph_for(solo),
        owners=load_owners(solo),
        server_side=server_side,
        contested_threshold=solo.config.ingest.contested_threshold,
        source_authority=solo.config.ingest.source_authority,
        escalate_after=timedelta(days=solo.config.questions.escalate_days),
        auto_close_confidence=solo.config.questions.auto_close_confidence,
    )
    return context if now is None else dataclasses.replace(context, now=now)


def adopt_legacy_pairs(solo: Solo) -> list[Dispute]:
    """Adopt the store's M2b disagreement pairs as disputes; the disputes opened or joined.

    With no pair it returns [] and builds no context, so it upserts no person and reads no
    owners.toml. A pair is routed as any dispute is, with the classify role `[models]` names
    (adoption classifies nothing, so it spends nothing). On a blocked git store it returns []
    before it reads any pair (ruling M5b2b-R8-1); on a clone the `[solo]` person has not
    joined (`unjoined`) it returns [] too, nothing written, and the pairs wait for the join.
    """
    if store_blocked(solo.store):
        return []
    if not legacy_disagreement_pairs(solo.store):
        return []
    if unjoined(solo):
        return []
    context = ingest_context(solo, build_classifier(solo.config))
    return adopt_legacy_disagreements(solo.store, context=context, actor=solo.person_id)


def _reviews_question_here(person_id: str, graph: ScopeGraph) -> Callable[[Item], bool]:
    """Whether the person reviews a flagged question (`is_kb_ask`), as the server's
    `_reviews_question` judges it, in a scope they read now in `graph`: they are its
    `assigned_expert`, or, with none, an admin who did not ask it. Anything that is not a
    question fails."""
    admin = graph.is_admin(person_id)

    def reviews(item: Item) -> bool:
        question = item.core.question
        if not is_kb_ask(item) or question is None:
            return False
        if not graph.can_read(person_id, str(item.core.scope)):
            return False
        state = item.question_state
        expert = None if state is None else state.assigned_expert
        if expert is not None:
            return expert == person_id
        return admin and person_id != question.asked_by

    return reviews


def reviewable_here(solo: Solo) -> Callable[[Item], bool] | None:
    """The test that keeps the candidates the `[solo]` person reviews in the local queue:
    None off the team store, where every candidate is theirs.

    On the team store it mirrors the server's `reviewable`. A candidate that is not a
    question (`is_kb_ask`) passes only when the `[solo]` person authored it: the queue as it
    was before M4a, so another member's fact candidate under the kb-ask harvester id never
    reaches them. A flagged question passes only in a scope they read now, and only when
    they are its reviewer: its `assigned_expert`, or, with none, an admin who did not ask
    it. So the operator never sees, settles or rewrites their own flagged question in a
    team or org scope, whatever role they hold; nor one whose scope they have since left.
    A team source's candidate never passes, though it names the operator as its linked
    speaker: it is reviewed by its source's owner or delegate on the server.
    """
    if not solo.on_team_store:
        return None
    person_id = solo.person_id
    reviews_question = _reviews_question_here(person_id, graph_for(solo))

    def reviews(item: Item) -> bool:
        if not is_kb_ask(item):
            return item.core.author.person_id == person_id and not is_team_source(item)
        return reviews_question(item)

    return reviews


def mine_here(solo: Solo) -> Callable[[Item], bool] | None:
    """The test that keeps the expired items the `[solo]` person lists, shows and requeues
    locally: None off the team store, where every item is theirs.

    On the team store it mirrors the server's `mine`, which is `reviewable_here` for an item
    in any status: an item in a scope they read now that they authored, when it is not a
    question, or a flagged question they review (its `assigned_expert`, or, with none, an
    admin who did not ask it). The expired items in the scopes they read are many members'
    review queues, so another member's expired candidate fails, and so does the operator's
    own expired flagged question in a team or org scope that someone else reviews: its
    asker never revives it, as they never approve it. A team source's item never passes, as
    in `reviewable_here`.
    """
    if not solo.on_team_store:
        return None
    person_id = solo.person_id
    graph = graph_for(solo)
    reviews_question = _reviews_question_here(person_id, graph)

    def mine(item: Item) -> bool:
        if not graph.can_read(person_id, str(item.core.scope)):
            return False
        if not is_kb_ask(item):
            return item.core.author.person_id == person_id and not is_team_source(item)
        return reviews_question(item)

    return mine


def readable_disputes(solo: Solo) -> list[Dispute]:
    """The open disputes in the scopes the `[solo]` reader can read, by opened_at."""
    scopes = solo.reader.scopes
    return solo.store.list_disputes(scopes=None if scopes is None else sorted(scopes))
