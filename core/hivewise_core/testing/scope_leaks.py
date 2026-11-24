"""The scope-leak contract. Subclass, provide a `store` fixture, and every test runs against it.

Every way an item, a dispute, a notice or an open question could cross a scope boundary,
written once over the `Store` protocol and the core functions (spec Evaluation and testing:
zero scope leaks; the note on dispute threads), so every adapter, Postgres in M3b too, passes
the same pins.

Each test reads as a person of `team_graph()`, over the team `seed_team` writes (the `seeded`
fixture; the server's scope-leak suite seeds the same team). A leak test that passed on an
empty result would prove nothing, so each first shows that a reader who should see the item
does. A member push is built as review leaves it, `put_candidate`, `approve` and
`sign_items`, so a step-1 rejection has a candidate row to discard. A failure here is a
leak: it is fixed in the module that owns the rule, never here.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hivewise_core import review
from hivewise_core.classify import ClassifyLabel, ClassifyRole
from hivewise_core.disputes import (
    RulingOutcome,
    dispute_participants,
    open_or_join,
    rule,
    sides_for,
)
from hivewise_core.erasure import erasure_status, forget_person_reported, forget_reported
from hivewise_core.errors import NotAuthorised, NotFound
from hivewise_core.feedback import kb_feedback
from hivewise_core.ingest import WIDER_CONFLICT, WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import (
    IngestContext,
    notice_for_item,
    notice_for_source,
    visible_notices,
)
from hivewise_core.keys import generate_private_key, public_key_text, sign_items
from hivewise_core.models import (
    Completer,
    Completion,
    FakeCompleter,
    FakeEmbedder,
    OfflineCompleter,
    TokenBudget,
    Usage,
    data_payload,
)
from hivewise_core.notifier import (
    PROPOSAL_RESEND_AFTER,
    enqueue_dispute_threads,
    enqueue_notices,
)
from hivewise_core.owners import OwnersEntry, OwnersFile
from hivewise_core.portable.fallback import write_fallback
from hivewise_core.portable.layout import parse_item, safe_name
from hivewise_core.privacy.pipeline import PipelineConfig
from hivewise_core.questions import (
    AskResult,
    confirm_answer,
    kb_ask,
    question_counts,
    questions_for,
    questions_without_expert,
    reject_answer,
)
from hivewise_core.records import (
    Dispute,
    KeyRecord,
    MessageKind,
    MessageState,
    Notice,
    NoticeKind,
    OutboxMessage,
    Principal,
)
from hivewise_core.schema import (
    Approval,
    Author,
    Item,
    Kind,
    Link,
    LinkType,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.serving import (
    ANSWER_K_MAX,
    answered_questions,
    kb_answer,
    kb_brief,
    kb_search,
)
from hivewise_core.sources import harvest_source
from hivewise_core.store import SEARCH_MAX, Reader, SearchHit, SearchQuery, Store
from hivewise_core.testing.factories import (
    ALICE,
    BOB,
    SOLO,
    T0,
    TEAM_PERSONS,
    FakeClock,
    make_dispute,
    make_item,
    make_key,
    team_graph,
)
from hivewise_core.testing.questions import Scripted, make_question, propose, question_context
from hivewise_core.testing.sources import (
    MODELS,
    FakeConnector,
    graph_of,
    meeting,
    notify,
    opted_in,
    source_config,
    team_roles,
)
from hivewise_core.testing.transport import FakeTransport, Sent, deliver
from hivewise_core.wire import ErasureReportView
from hivewise_core.withdrawal import compromise_key, retract

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
DAVE = Author(person_id="p4", display_name="Dave", harvester_id="h4")  # in no team, no org

PLATFORM = Scope(kind="team", id="platform")
FINANCE = Scope(kind="team", id="finance")
ACME = Scope(kind="org", id="acme")
# Where every contract question is asked: a synthetic chat thread.
ASKED_AT = "https://chat.example.test/t/leaks"
# What an erasure report must never show a runner who reads no team: the seeded platform
# members' claims, a team scope, a session source's link, alice's name, and "Carol", the
# co-contributor name of the entry `merge_copy` puts into the hidden item before each test
# that probes it erases that item.
OUTSIDE = ("Thursday", "Tuesday", "team:platform", "session://", "Alice", "Carol")
# An UNDELETABLE kept reply's ref (`slack:<channel>:<ts>`): location metadata whose channel
# id an admin reading no scope must never be shown (rulings R3-1 and R4-1).
KEPT_REF = "slack:C0PLATFORM:1700000000.000100"


@dataclass
class Seeded:
    """What the `seeded` fixture wrote, each item as the store holds it.

    `items` is one item per scope, by scope string; `members` each dispute's two members in
    its `item_ids` order (`members["platform"][1]` is dave's item); `keys` each person's
    enrolled key and its record, by person id; `notices` the one notice each of p1 and p2
    holds, by recipient.
    """

    items: dict[str, Item]
    disputes: dict[str, Dispute]
    members: dict[str, list[Item]]
    keys: dict[str, tuple[Ed25519PrivateKey, KeyRecord]]
    notices: dict[str, Notice]


class _Labels:
    """A classify completer that labels each pair by the existing item's claim, and
    `default` for a claim it was not given."""

    model_id = "scope-leak-labels"

    def __init__(
        self,
        labels: Mapping[str, ClassifyLabel] | None = None,
        default: ClassifyLabel = ClassifyLabel.UNRELATED,
    ) -> None:
        self._labels = dict(labels or {})
        self._default = default

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        existing = json.loads(data_payload(prompt))["existing"]["claim"]
        label = self._labels.get(existing, self._default)
        return Completion(data={"label": label.value}, usage=Usage())


def _context(clock: FakeClock, labels: _Labels | None = None) -> IngestContext:
    """A member-push context over the team graph, on the store's clock, with no listed
    experts; it labels every pair unrelated unless `labels` says otherwise."""
    return IngestContext(
        classifier=ClassifyRole(
            _Labels() if labels is None else labels, TokenBudget("classify", None)
        ),
        shortlist_k=10,
        graph=team_graph(),
        owners=OwnersFile.empty(),
        now=clock,
    )


def _push(
    store: Store, seeded: Seeded, context: IngestContext, *, approver: str, **core: Any
) -> WriteResult:
    """A member push as review leaves it: the candidate put, approved by `approver`, signed
    with `approver`'s seeded key, then ingested in `context`."""
    candidate = make_item(Status.CANDIDATE, **core)
    store.put_candidate(candidate)
    approved = store.approve(candidate.core.id, approver)
    [signed] = sign_items([approved], *seeded.keys[approver])
    [result] = ingest(store, [signed], actor=approver, context=context)
    return result


def _stored(store: Store, item_id: str) -> Item:
    """The item as the store holds it, read unrestricted."""
    item = store.get(item_id, SOLO)
    assert item is not None
    return item


def merge_copy(store: Store, target: Item, author: Author, *, at: datetime) -> str:
    """A copy by `author` merged into `target`, with a session source and no corroborator,
    so `author` is the target's one co-contributor; the copy's id."""
    copy = make_item(claim=f"{author.display_name}'s copy of it.", author=author)
    link = f"session://{author.person_id}"
    source = Source(type="session", link=link, excerpt="said so", captured_at=at)
    store.merge(
        target.core.id,
        copy.core.id,
        [source],
        None,
        author=author,
        content_hash=copy.content_hash,
        actor="test",
    )
    return copy.core.id


def _forgotten(
    store: Store, item_id: str, *, person_id: str, context: IngestContext
) -> ErasureReportView:
    """`person_id` forgets `item_id` (not for everyone), reading as their reader in
    `context.graph`: the report."""
    return forget_reported(
        store,
        item_id,
        person_id=person_id,
        everyone=False,
        reader=context.graph.reader(person_id),
        context=context,
        actor=person_id,
    )


def _erased(
    store: Store, person_id: str, *, runner: str, context: IngestContext
) -> ErasureReportView:
    """`runner` erases `person_id`, reading as the runner's reader in `context.graph`: the
    report."""
    return forget_person_reported(
        store,
        person_id,
        runner=runner,
        reader=context.graph.reader(runner),
        context=context,
        actor=runner,
    )


def _ids(items: Iterable[Item]) -> list[str]:
    return [item.core.id for item in items]


def _hit_ids(hits: Iterable[SearchHit]) -> set[str]:
    return {hit.item.core.id for hit in hits}


def _vote(store: Store, context: IngestContext, item_id: str, principal: Principal) -> None:
    """A human "wrong" vote, reading as the principal's person, as the CLI casts it."""
    assert principal.person_id is not None
    kb_feedback(
        store,
        item_id=item_id,
        principal=principal,
        value="wrong",
        reader=context.graph.reader(principal.person_id),
        screen_completer=OfflineCompleter(),
        screen_budget=TokenBudget("screen", None),
        blocklist=(),
        context=context,
        actor=principal.id,
    )


def _served(store: Store, reader: Reader, question: str, *, now: datetime) -> set[str]:
    """Every id a serving call or a default search gives `reader` for `question`: kb_search,
    kb_answer's citations, the brief's decisions and disputes, and the store's own search."""
    searched = kb_search(store, reader=reader, query=question, k=SEARCH_MAX)
    answer = kb_answer(
        store,
        reader=reader,
        question=question,
        answer_completer=OfflineCompleter(),
        k=ANSWER_K_MAX,
    )
    brief = kb_brief(store, reader=reader, now=now)
    hits = store.search(SearchQuery(text=question, k=SEARCH_MAX), reader)
    cited = [*searched, *answer.citations, *brief.decisions, *brief.disputes]
    return {citation.id for citation in cited} | _hit_ids(hits)


def _deploys(*experts: str) -> OwnersFile:
    """An owners file listing `experts`, in order, for `deploys`, every contract question's
    topic."""
    return OwnersFile(entries=[OwnersEntry(topic="deploys", experts=list(experts))])


def _ask(
    store: Store,
    context: IngestContext,
    question: str,
    *,
    asker: Author,
    scope: Scope,
    reader: Reader | None = None,
    screen: Completer | None = None,
) -> AskResult:
    """`asker` asks `question` in `scope`, tagged `deploys`, reading as `reader` (the asker's
    reader in `context.graph` when None) and screened by `screen` (offline when None)."""
    assert asker.person_id is not None
    return kb_ask(
        store,
        question=question,
        where=ASKED_AT,
        scope=scope,
        topics=["deploys"],
        asker=asker,
        reader=reader or context.graph.reader(asker.person_id),
        screen_completer=screen or OfflineCompleter(),
        screen_budget=TokenBudget("screen", None),
        blocklist=(),
        context=context,
        actor=asker.person_id,
    )


def _opened(
    store: Store, context: IngestContext, question: str, *, asker: Author, scope: Scope
) -> AskResult:
    """`_ask`, which must open the question: its result."""
    asked = _ask(store, context, question, asker=asker, scope=scope)
    assert asked.outcome == "opened" and asked.id is not None
    return asked


def _fact(
    store: Store, context: IngestContext, claim: str, *, scope: Scope, author: Author
) -> Item:
    """`author`'s fact in `scope`, approved by them and ingested in `context`, so step 7
    matches it against the open questions; the fact as stored."""
    assert author.person_id is not None
    approval = Approval(approver=author.person_id, approved_at=context.now())
    fact = make_item(Status.CANDIDATE, claim=claim, scope=scope, author=author, approval=approval)
    [result] = ingest(store, [fact], actor=author.person_id, context=context)
    assert result.outcome is WriteOutcome.WRITTEN
    return _stored(store, result.id)


def _proposals(store: Store, question_id: str | None) -> list[str]:
    """The question's stored `proposed_answers`."""
    assert question_id is not None
    state = _stored(store, question_id).question_state
    assert state is not None
    return state.proposed_answers


def _without_teams(person_id: str) -> ScopeGraph:
    """The team graph with `person_id` moved out of every team; their org is kept."""
    return ScopeGraph.from_persons(
        person.replace(teams=[]) if person.person_id == person_id else person
        for person in TEAM_PERSONS
    )


def _listed_questions(store: Store) -> tuple[str, str]:
    """Two active questions put straight into the store: bob's in team:finance, with no
    expert, and carol's in team:platform, whose stale expert is bob, who never read it. Each
    question listing would show bob both, were it not held to his scopes. Their ids,
    finance first."""
    active = Status.ACTIVE
    finance = make_question("When does the ledger close?", asker=BOB, scope=FINANCE, status=active)
    platform = make_question(
        "When is the platform deploys window?",
        asker=CAROL,
        status=active,
        question_state=QuestionState(assigned_expert="p2"),
    )
    store.insert([finance, platform], actor="ingest")
    return finance.core.id, platform.core.id


def _question_listings(store: Store, reader: Reader, clock: FakeClock) -> list[list[str]]:
    """What each reader-facing question listing gives `reader`, as bob: `questions_for`,
    `questions_without_expert` and the brief's open questions, each as sorted ids."""
    context = question_context(clock)
    involved = questions_for(store, person_id="p2", reader=reader, context=context)
    unrouted = questions_without_expert(store, graph=team_graph(), reader=reader)
    briefed = kb_brief(store, reader=reader, now=clock.now).open_questions
    return [
        sorted(view.question.id for view in involved),
        sorted(question.core.id for question in unrouted),
        sorted(citation.id for citation in briefed),
    ]


def seed_team(store: Store, clock: FakeClock) -> Seeded:
    """Write the team every scope-leak test reads: TEAM_PERSONS, then one decision per scope,
    a second in each team scope, a dispute over each team's two (all four members disputed),
    a notice each for p1 and p2, and a key per person.

    Each person is stored with the OIDC subject `sub-<person_id>`, so a server test's
    `issuer.token(f"sub-{person_id}")` is that person's bearer; the contract's own
    assertions read `team_graph()`, never the stored persons. The platform dispute's members
    are alice's item and one dave wrote and alice approved: a linked author who reads no
    team. The finance dispute's are bob's two.
    """
    for person in TEAM_PERSONS:
        subject = f"sub-{person.person_id}"
        identities = person.identities.replace(oidc_subject=subject)
        store.put_person(person.replace(identities=identities), actor="seed")

    def kept(scope: Scope, claim: str, author: Author, approver: str, status: Status) -> Item:
        approval = Approval(approver=approver, approved_at=clock.now)
        item = make_item(
            status,
            kind=Kind.DECISION,
            claim=claim,
            scope=scope,
            author=author,
            approval=approval,
        )
        store.insert([item], actor="seed")
        return _stored(store, item.core.id)

    active, disputed = Status.ACTIVE, Status.DISPUTED
    mine = kept(
        Scope(kind="person", id="p1"),
        "Alice deploys from the release branch.",
        ALICE,
        "p1",
        active,
    )
    members = {
        "platform": [
            kept(PLATFORM, "Platform deploys happen on Tuesday.", ALICE, "p1", disputed),
            kept(PLATFORM, "Platform deploys happen on Thursday.", DAVE, "p1", disputed),
        ],
        "finance": [
            kept(FINANCE, "Finance deploys happen on Monday.", BOB, "p2", disputed),
            kept(FINANCE, "Finance deploys happen on Friday.", BOB, "p2", disputed),
        ],
    }
    org = kept(ACME, "Acme deploys need a change ticket.", CAROL, "p3", active)
    disputes = {
        "platform": make_dispute(
            _ids(members["platform"]), scope=str(PLATFORM), owner="p1", opened_at=clock.now
        ),
        "finance": make_dispute(
            _ids(members["finance"]), scope=str(FINANCE), owner="p2", opened_at=clock.now
        ),
    }
    for dispute in disputes.values():
        store.open_dispute(dispute, actor="seed")
    bobs_entry = Source(
        type="session", link="session://bob", excerpt="finance deploys", captured_at=clock.now
    )
    notices = {
        "p1": notice_for_item(mine, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=clock.now),
        "p2": notice_for_source(
            bobs_entry,
            kind=NoticeKind.CO_CONTRIBUTOR,
            recipient="p2",
            item_id=None,
            now=clock.now,
        ),
    }
    for notice in notices.values():
        store.put_notice(notice, actor="seed")
    keys: dict[str, tuple[Ed25519PrivateKey, KeyRecord]] = {}
    for person in TEAM_PERSONS:
        key = generate_private_key()
        record = make_key(person.person_id, public_key=public_key_text(key))
        store.put_key(record, actor="seed")
        keys[person.person_id] = (key, record)
    return Seeded(
        items={
            str(mine.core.scope): mine,
            str(PLATFORM): members["platform"][0],
            str(FINANCE): members["finance"][0],
            str(ACME): org,
        },
        disputes=disputes,
        members=members,
        keys=keys,
        notices=notices,
    )


class ScopeLeakContract:
    @pytest.fixture
    def embedder(self) -> FakeEmbedder:
        return FakeEmbedder(dimension=64)

    @pytest.fixture
    def clock(self) -> FakeClock:
        return FakeClock()

    @pytest.fixture
    def store(
        self, embedder: FakeEmbedder, clock: FakeClock
    ) -> Store:  # pragma: no cover - overridden
        raise NotImplementedError("adapter test module must override the store fixture")

    @pytest.fixture
    def seeded(self, store: Store, clock: FakeClock) -> Seeded:
        """The team `seed_team` writes."""
        return seed_team(store, clock)

    # --- reads ---------------------------------------------------------------------------

    def test_search_get_history_and_neighbours_never_cross_scopes(
        self, store: Store, seeded: Seeded
    ) -> None:
        graph = team_graph()
        alice = graph.reader("p1")
        mine, platform = seeded.items["person:p1"], seeded.items["team:platform"]
        daves = seeded.members["platform"][1]
        hidden = [mine, *seeded.members["platform"]]
        hidden_ids = set(_ids(hidden))
        org, finance = seeded.items["org:acme"], seeded.items["team:finance"]
        # Every hidden item is a link end of an item bob reads, and two are on the org
        # item's supersede chain.
        store.link(org.core.id, LinkType.RELATED, platform.core.id, actor="test")
        store.link(org.core.id, LinkType.SUPERSEDES, mine.core.id, actor="test")
        store.link(daves.core.id, LinkType.SUPERSEDED_BY, org.core.id, actor="test")
        store.link(finance.core.id, LinkType.RELATED, daves.core.id, actor="test")

        def probes(item: Item) -> tuple[SearchQuery, ...]:
            """The searches each reader runs for the item: by claim, in its scope, any status."""
            return (
                SearchQuery(text=item.core.claim, k=SEARCH_MAX),
                SearchQuery(text=item.core.claim, scopes={str(item.core.scope)}),
                SearchQuery(text=item.core.claim, statuses=set(Status), k=SEARCH_MAX),
            )

        # A reader of each hidden item finds it by claim, by every probe, by id and as a
        # neighbour, and sees it as a link end and on the org item's history.
        for item in hidden:
            assert store.get(item.core.id, alice) is not None
            assert item.core.id in _hit_ids(store.search(SearchQuery(text=item.core.claim), alice))
            for query in probes(item):
                assert item.core.id in _hit_ids(store.search(query, alice))
            assert store.history(item.core.id, alice) != []
            probe = make_item(claim=item.core.claim, scope=item.core.scope)
            near = store.neighbours(probe, SEARCH_MAX, graph.related(str(item.core.scope)))
            assert item.core.id in _hit_ids(near)
        org_for_alice = store.get(org.core.id, alice)
        assert org_for_alice is not None
        assert {link.to_id for link in org_for_alice.links} == {platform.core.id, mine.core.id}
        org_history = store.history(org.core.id, alice)
        chain = [e for e in org_history if e.kind != "audit"]
        assert {e.item_id for e in chain} == {mine.core.id, daves.core.id}
        # Alice sees the org item's link events, so bob seeing none below is no empty read.
        assert [e for e in org_history if (e.action or "").startswith("link:")]
        unrestricted = _stored(store, finance.core.id)
        assert [link.to_id for link in unrestricted.links] == [daves.core.id]

        # Bob reads finance and the org; dave, who wrote a platform item, reads neither team.
        for person_id in ("p2", "p4"):
            reader = graph.reader(person_id)
            for item in hidden:
                assert store.get(item.core.id, reader) is None
                for query in probes(item):
                    assert hidden_ids.isdisjoint(_hit_ids(store.search(query, reader)))
                with pytest.raises(NotFound):
                    store.history(item.core.id, reader)

        bob = graph.reader("p2")
        for holder in (org, finance):
            got = store.get(holder.core.id, bob)
            assert got is not None
            assert hidden_ids.isdisjoint(link.to_id for link in got.links)
            hits = store.search(SearchQuery(text=holder.core.claim, k=SEARCH_MAX), bob)
            [hit] = [h for h in hits if h.item.core.id == holder.core.id]
            assert hidden_ids.isdisjoint(link.to_id for link in hit.item.links)
            history = store.history(holder.core.id, bob)
            # Only the holder's own audit entries: no chain entry, no link event, names an
            # end bob cannot read.
            assert history != [] and {e.item_id for e in history} == {holder.core.id}
            assert not [e for e in history if (e.action or "").startswith("link:")]

        # Ingest's shortlist over the finance scopes never reaches a hidden item, even for a
        # probe stating its exact claim.
        finance_scopes = graph.related(str(FINANCE))
        for item in hidden:
            probe = make_item(claim=item.core.claim, scope=FINANCE, author=BOB)
            shortlist = _hit_ids(store.neighbours(probe, SEARCH_MAX, finance_scopes))
            assert set(_ids(seeded.members["finance"])) | {org.core.id} <= shortlist
            assert hidden_ids.isdisjoint(shortlist)

    def test_serving_tools_respect_the_reader(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        hidden = [seeded.items["person:p1"], *seeded.members["platform"]]
        hidden_ids = set(_ids(hidden))
        platform = seeded.items["team:platform"]
        platform_ids = sorted(_ids(seeded.members["platform"]))

        alice = graph.reader("p1")
        question = platform.core.claim
        assert platform.core.id in {c.id for c in kb_search(store, reader=alice, query=question)}
        answer = kb_answer(
            store, reader=alice, question=question, answer_completer=OfflineCompleter()
        )
        assert answer.status == "disputed"
        assert sorted(c.id for c in answer.citations) == platform_ids
        brief = kb_brief(store, reader=alice, now=clock.now)
        assert platform.core.id in {c.id for c in brief.decisions}
        assert sorted(c.id for c in brief.disputes) == platform_ids

        # Bob reads another team; dave wrote a platform item but reads no team. Neither is
        # served a hidden item, even asking for its exact claim.
        for person_id in ("p2", "p4"):
            reader = graph.reader(person_id)
            for item in hidden:
                assert hidden_ids.isdisjoint(_served(store, reader, item.core.claim, now=clock.now))
        bobs = kb_brief(store, reader=graph.reader("p2"), now=clock.now)
        assert seeded.items["team:finance"].core.id in {c.id for c in bobs.decisions}
        assert sorted(c.id for c in bobs.disputes) == sorted(_ids(seeded.members["finance"]))
        assert kb_brief(store, reader=graph.reader("p4"), now=clock.now).disputes == []

    # --- disputes and notices ------------------------------------------------------------

    def test_dispute_members_and_notices_go_only_to_readers(  # Review Focus 1
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        platform = seeded.disputes["platform"]
        first, daves = seeded.members["platform"]
        assert daves.core.author.person_id == "p4"
        # A dispute's thread is its readers: dave wrote a member and is left out.
        assert dispute_participants(platform, store=store, graph=graph) == ["p1"]
        finance = seeded.disputes["finance"]
        assert dispute_participants(finance, store=store, graph=graph) == ["p2"]
        # A side goes only to a reader of it.
        assert _ids(sides_for(store, first, reader=graph.reader("p1"))) == [daves.core.id]
        for person_id in ("p2", "p4"):
            reader = graph.reader(person_id)
            assert sides_for(store, first, reader=reader) == []
            assert sides_for(store, daves, reader=reader) == []
        assert store.list_notices("p1") == [seeded.notices["p1"]]
        assert store.list_notices("p2") == [seeded.notices["p2"]]

        # A newer org item contradicting both platform members flags each of them; only the
        # author who reads the scope is asked for a wider-scoped copy.
        clock.tick(hours=1)
        labels = _Labels({m.core.claim: ClassifyLabel.CONTRADICTS for m in (first, daves)})
        pushed = _push(
            store,
            seeded,
            _context(clock, labels),
            approver="p3",
            claim="Acme deploys happen on Saturday.",
            scope=ACME,
            author=CAROL,
            valid_from=T0 + timedelta(days=1),
        )
        assert pushed.outcome is WriteOutcome.WRITTEN
        for member in (first, daves):
            stored = _stored(store, member.core.id)
            assert WIDER_CONFLICT in stored.flags and stored.status is Status.DISPUTED
        assert store.list_notices("p4", include_dismissed=True) == []
        assert store.notices_for(daves.core.id) == []
        alices = [(n.kind, n.item_id) for n in store.list_notices("p1")]
        wider = NoticeKind.WIDER_CONFLICT
        assert alices == [(wider, seeded.items["person:p1"].core.id), (wider, first.core.id)]
        # No dispute crosses scopes: the org item is in none, and the platform one stands.
        assert store.list_disputes(item_id=pushed.id, open_only=False) == []
        assert store.get_dispute(platform.id) == platform
        # Every notice the store holds is addressed to a reader of the item it names.
        for person in TEAM_PERSONS:
            for notice in store.list_notices(person.person_id, include_dismissed=True):
                if notice.item_id is not None:
                    scope = str(_stored(store, notice.item_id).core.scope)
                    assert graph.can_read(person.person_id, scope)

    def test_kb_brief_never_lists_disputes_with_scopes_none_for_a_restricted_reader(
        self,
        store: Store,
        seeded: Seeded,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        asked: list[Sequence[str] | None] = []
        real = store.list_disputes

        def recorded(**kwargs: Any) -> list[Dispute]:
            asked.append(kwargs.get("scopes"))
            return real(**kwargs)

        monkeypatch.setattr(store, "list_disputes", recorded)
        graph = team_graph()
        bob = graph.reader("p2")
        assert bob.scopes is not None
        brief = kb_brief(store, reader=bob, now=clock.now)
        assert sorted(c.id for c in brief.disputes) == sorted(_ids(seeded.members["finance"]))
        assert asked == [sorted(bob.scopes)]
        # The store answers bob's scopes with his team's dispute alone.
        assert [d.id for d in real(scopes=sorted(bob.scopes))] == [seeded.disputes["finance"].id]
        # Every person, with no scope and with each seeded scope asked for by name.
        for person in TEAM_PERSONS:
            reader = graph.reader(person.person_id)
            assert reader.scopes is not None
            for scope in (None, *seeded.items):
                asked.clear()
                kb_brief(store, reader=reader, scope=scope, now=clock.now)
                assert asked != [] and None not in asked
                assert all(set(scopes or ()) <= reader.scopes for scopes in asked)

    # --- ingest --------------------------------------------------------------------------

    def test_cross_scope_acts_change_only_the_narrower_item(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        org = seeded.items["org:acme"]
        org_before = _stored(store, org.core.id)
        org_audit = store.query_audit(item_id=org.core.id)
        clock.tick(hours=1)

        # A narrower push, newer than the org item and contradicting it, is flagged, and its
        # author, a reader, is asked for a wider-scoped copy.
        contradicts = _Labels({org.core.claim: ClassifyLabel.CONTRADICTS})
        newer = _push(
            store,
            seeded,
            _context(clock, contradicts),
            approver="p1",
            claim="Platform deploys need no change ticket.",
            scope=PLATFORM,
            valid_from=T0 + timedelta(days=1),
        )
        assert newer.outcome is WriteOutcome.WRITTEN
        flagged = _stored(store, newer.id)
        assert (flagged.status, flagged.flags, flagged.links) == (
            Status.ACTIVE,
            [WIDER_CONFLICT],
            [],
        )
        asked = [n.item_id for n in store.list_notices("p1") if n.kind is NoticeKind.WIDER_CONFLICT]
        assert asked == [seeded.items["person:p1"].core.id, newer.id]

        # An older narrower push the org item supersedes is written superseded, linked to it.
        supersedes = _Labels({org.core.claim: ClassifyLabel.SUPERSEDES})
        older = _push(
            store,
            seeded,
            _context(clock, supersedes),
            approver="p1",
            claim="Platform deploys needed a change ticket from March.",
            scope=PLATFORM,
            valid_from=T0 - timedelta(days=1),
        )
        assert older.outcome is WriteOutcome.WRITTEN
        superseded = _stored(store, older.id)
        assert (superseded.status, superseded.valid_to) == (Status.SUPERSEDED, org.core.valid_from)
        assert superseded.links == [Link(type=LinkType.SUPERSEDED_BY, to_id=org.core.id)]

        # A wider push that a newer narrower item would supersede is written as pushed; the
        # narrower item is flagged and its author, a reader, asked.
        fridays = seeded.members["finance"][1]
        wider = _push(
            store,
            seeded,
            _context(clock, _Labels({fridays.core.claim: ClassifyLabel.SUPERSEDES})),
            approver="p3",
            claim="Acme deploys happen on any weekday.",
            scope=ACME,
            author=CAROL,
            valid_from=T0 - timedelta(days=2),
        )
        assert wider.outcome is WriteOutcome.WRITTEN
        written = _stored(store, wider.id)
        assert (written.status, written.flags, written.links, written.valid_to) == (
            Status.ACTIVE,
            [],
            [],
            None,
        )
        narrower = _stored(store, fridays.core.id)
        assert (narrower.status, narrower.flags) == (Status.DISPUTED, [WIDER_CONFLICT])
        bobs = [n.item_id for n in store.list_notices("p2") if n.kind is NoticeKind.WIDER_CONFLICT]
        assert bobs == [fridays.core.id]

        # The org item, the wider end of the first two pairs, is as it was, with no new audit.
        assert _stored(store, org.core.id) == org_before
        assert store.query_audit(item_id=org.core.id) == org_audit

    def test_a_vote_a_ruling_and_a_retraction_from_a_non_reader_are_refused(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        context = _context(clock)
        dispute = seeded.disputes["platform"]
        item_id = seeded.members["platform"][0].core.id
        # A reader of the scope reads the item, and her vote counts.
        assert store.get(item_id, graph.reader("p3")) is not None
        _vote(store, context, item_id, Principal(id="p3", person_id="p3", kind="human"))
        voted = _stored(store, item_id)
        assert [vote.principal.id for vote in store.list_votes(item_id)] == ["p3"]

        # Bob reads another team; dave wrote the dispute's other member but reads no team.
        for person_id in ("p2", "p4"):
            human = Principal(id=person_id, person_id=person_id, kind="human")
            with pytest.raises(NotFound):
                _vote(store, context, item_id, human)
            with pytest.raises(NotAuthorised):
                retract(store, item_id, person_id=person_id, context=context, actor=person_id)
            with pytest.raises(NotAuthorised):
                rule(
                    store,
                    dispute.id,
                    outcome=RulingOutcome.KEEP,
                    owner=person_id,
                    keep_id=item_id,
                    context=context,
                    blocklist=(),
                    actor=person_id,
                )
        # An owner who cannot read the scope may not rule either.
        store.update_dispute(dispute.id, owner="p4", actor="test")
        with pytest.raises(NotAuthorised):
            rule(
                store,
                dispute.id,
                outcome=RulingOutcome.KEEP,
                owner="p4",
                keep_id=item_id,
                context=context,
                blocklist=(),
                actor="p4",
            )
        store.update_dispute(dispute.id, owner="p1", actor="test")

        refused = [
            (event.action, event.actor)
            for event in store.query_audit(item_id=item_id)
            if event.action.startswith("refused_")
        ]
        per_person = ["refused_feedback", "refused_retract", "refused_rule"]
        assert refused == [
            *((action, "p2") for action in per_person),
            *((action, "p4") for action in per_person),
            ("refused_rule", "p4"),
        ]
        # Nothing was written: one vote, the item as it was, no tombstone, the dispute open.
        assert [vote.principal.id for vote in store.list_votes(item_id)] == ["p3"]
        assert _stored(store, item_id) == voted
        assert store.tombstones_since(T0 - timedelta(days=1)) == []
        assert store.get_dispute(dispute.id) == dispute
        # The owner, a reader, rules on the same dispute.
        ruled = rule(
            store,
            dispute.id,
            outcome=RulingOutcome.KEEP,
            owner="p1",
            keep_id=item_id,
            context=context,
            blocklist=(),
            actor="p1",
        )
        assert ruled.superseded == list(dispute.item_ids)

    def test_a_revoked_keys_push_is_rejected(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        context = _context(clock)
        alice = team_graph().reader("p1")
        clock.tick(hours=1)
        before = "Platform deploys pause during the freeze."
        accepted = _push(store, seeded, context, approver="p1", claim=before, scope=PLATFORM)
        assert accepted.outcome is WriteOutcome.WRITTEN
        assert accepted.id in {c.id for c in kb_search(store, reader=alice, query=before)}

        _, record = seeded.keys["p1"]
        store.revoke_key(record.key_id, revoked_at=clock.tick(hours=1), actor="p1")
        after = "Platform deploys resume after the freeze."
        rejected = _push(store, seeded, context, approver="p1", claim=after, scope=PLATFORM)
        assert (rejected.outcome, rejected.reason) == (WriteOutcome.REJECTED, "revoked_key")
        assert store.get(rejected.id, SOLO) is None  # its candidate row is discarded
        assert "reject_revoked_key" in [e.action for e in store.query_audit(item_id=rejected.id)]
        assert rejected.id not in {c.id for c in kb_search(store, reader=alice, query=after)}

    def test_unrelated_teams_are_never_shortlisted_or_disputed_together(
        self,
        store: Store,
        seeded: Seeded,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        shortlisted: list[str] = []
        real = store.neighbours

        def recorded(item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
            hits = real(item, k, scopes)
            shortlisted.extend(hit.item.core.id for hit in hits)
            return hits

        monkeypatch.setattr(store, "neighbours", recorded)
        team_of = {"platform": PLATFORM, "finance": FINANCE}
        hidden = {
            "platform": {seeded.items["person:p1"].core.id, *_ids(seeded.members["platform"])},
            "finance": set(_ids(seeded.members["finance"])),
        }
        # Each team pushes the other team's claim verbatim, labelled a contradiction of
        # everything it is asked about.
        for team, other, approver, author in (
            ("finance", "platform", "p2", BOB),
            ("platform", "finance", "p1", ALICE),
        ):
            before = {name: store.get_dispute(d.id) for name, d in seeded.disputes.items()}
            shortlisted.clear()
            clock.tick(hours=1)
            pushed = _push(
                store,
                seeded,
                _context(clock, _Labels(default=ClassifyLabel.CONTRADICTS)),
                approver=approver,
                claim=seeded.members[other][0].core.claim,
                scope=team_of[team],
                author=author,
            )
            assert pushed.outcome is WriteOutcome.WRITTEN
            assert set(_ids(seeded.members[team])) <= set(shortlisted)
            assert hidden[other].isdisjoint(shortlisted)
            # It joined its own team's dispute; the other team's is as it was.
            joined = store.get_dispute(seeded.disputes[team].id)
            own = before[team]
            assert joined is not None and own is not None
            assert joined.item_ids == [*own.item_ids, pushed.id]
            assert store.get_dispute(seeded.disputes[other].id) == before[other]
            assert [d.id for d in store.list_disputes(item_id=pushed.id, open_only=False)] == [
                seeded.disputes[team].id
            ]
            hidden[team].add(pushed.id)
        # No dispute, open or closed, names items of two scopes.
        for dispute in store.list_disputes(open_only=False):
            scopes = {str(_stored(store, member).core.scope) for member in dispute.item_ids}
            assert scopes == {dispute.scope}

    # --- withdrawal ----------------------------------------------------------------------

    def test_a_held_or_retracted_item_is_served_to_no_one(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        first, daves = seeded.members["platform"]
        org = seeded.items["org:acme"]
        # Carol pushes a decision that joins the platform dispute.
        clock.tick(hours=1)
        labels = _Labels({m.core.claim: ClassifyLabel.CONTRADICTS for m in (first, daves)})
        claim = "Platform deploys happen on Wednesday."
        pushed = _push(
            store,
            seeded,
            _context(clock, labels),
            approver="p3",
            kind=Kind.DECISION,
            claim=claim,
            scope=PLATFORM,
            author=CAROL,
        )
        assert pushed.outcome is WriteOutcome.WRITTEN
        held = pushed.id
        joined = store.get_dispute(seeded.disputes["platform"].id)
        assert joined is not None and joined.item_ids == [first.core.id, daves.core.id, held]
        # Its readers are served it, and the org decision's readers are served that.
        for person_id in ("p1", "p3"):
            reader = graph.reader(person_id)
            assert held in _served(store, reader, claim, now=clock.now)
            assert held in _ids(sides_for(store, first, reader=reader))
        for person_id in ("p1", "p2", "p3"):
            served = _served(store, graph.reader(person_id), org.core.claim, now=clock.now)
            assert org.core.id in served

        # Carol's key is revoked as compromised before her push, and she retracts the org item.
        context = _context(clock)
        clock.tick(hours=1)
        _, record = seeded.keys["p3"]
        report = compromise_key(
            store,
            record.key_id,
            compromised_since=T0,
            reason=None,
            person_id="p3",
            context=context,
            actor="p3",
        )
        assert report.held == [held]
        retract(store, org.core.id, person_id="p3", context=context, actor="p3")
        statuses = (_stored(store, held).status, _stored(store, org.core.id).status)
        assert statuses == (Status.HELD, Status.RETRACTED)

        gone = {held, org.core.id}
        for reader in [*(graph.reader(p.person_id) for p in TEAM_PERSONS), SOLO]:
            for question in (claim, org.core.claim):
                assert gone.isdisjoint(_served(store, reader, question, now=clock.now))
            assert gone.isdisjoint(_ids(sides_for(store, first, reader=reader)))
        # The dispute the held item left still lists its two members, and only those.
        brief = kb_brief(store, reader=graph.reader("p1"), now=clock.now)
        assert sorted(c.id for c in brief.disputes) == sorted([first.core.id, daves.core.id])

    # --- open questions ------------------------------------------------------------------

    def test_questions_and_proposals_go_only_to_readers(  # Review Focus 1
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        question = "When is the platform deploys window?"
        claim = "The platform deploys window is Tuesday morning."
        org_question = "Who signs off acme deploys?"
        org_claim = "Acme deploys are signed off by the release lead."
        answers = {(question, claim): 0.9, (org_question, org_claim): 0.9}
        context = question_context(clock, owners=_deploys("p1"), scripted=Scripted(answers=answers))
        # Carol asks Q in team:platform, routed to alice; bob asks O in org:acme; alice's
        # platform fact F is proposed for Q, and carol's org fact G for O.
        asked = _opened(store, context, question, asker=CAROL, scope=PLATFORM)
        assert asked.assigned_expert == "p1"
        qid = asked.id
        assert qid is not None
        oid = _opened(store, context, org_question, asker=BOB, scope=ACME).id
        clock.tick(hours=1)
        fid = _fact(store, context, claim, scope=PLATFORM, author=ALICE).core.id
        gid = _fact(store, context, org_claim, scope=ACME, author=CAROL).core.id
        assert _proposals(store, qid) == [fid] and _proposals(store, oid) == [gid]
        hidden = {qid, fid, *_ids(seeded.members["platform"]), seeded.items["person:p1"].core.id}

        def searched(reader: Reader, text: str) -> set[str]:
            found = kb_search(store, reader=reader, query=text, kinds=[Kind.OPEN_QUESTION])
            return {citation.id for citation in found}

        def briefed(reader: Reader) -> list[str]:
            return [c.id for c in kb_brief(store, reader=reader, now=clock.now).open_questions]

        # The positive controls: carol sees Q with F among its proposals, in her brief and
        # in a search for open questions.
        carol = graph.reader("p3")
        [view] = questions_for(store, person_id="p3", reader=carol, context=context)
        assert view.question.id == qid and [p.id for p in view.proposals] == [fid]
        assert view.confirmable == [fid]
        assert qid in briefed(carol)
        assert qid in searched(carol, question)
        assert qid in {n.item_id for n in visible_notices(store, "p3", reader=carol)}

        # Q's expert goes stale: bob, who never read team:platform, is named, as a reroute
        # missed would leave him. A reader of the scope sees him named.
        state = _stored(store, qid).question_state
        assert state is not None
        stale = state.model_copy(update={"assigned_expert": "p2"})
        store.update_question(qid, stale, actor="test")
        [view] = questions_for(store, person_id="p3", reader=carol, context=context)
        assert view.assigned_expert == "p2"

        # Bob (finance) sees his own O with G proposed, and neither Q nor F on any list,
        # though he is Q's named expert.
        bob = graph.reader("p2")
        [view] = questions_for(store, person_id="p2", reader=bob, context=context)
        assert view.question.id == oid and [p.id for p in view.proposals] == [gid]
        assert hidden.isdisjoint(p.id for p in view.proposals)
        counted = question_counts(store, person_id="p2", reader=bob, context=context)
        assert (counted.asked, counted.assigned, counted.proposals) == (1, 0, 1)
        assert briefed(bob) == [oid]
        assert oid in searched(bob, org_question)
        assert hidden.isdisjoint(searched(bob, question))
        bobs = store.list_notices("p2", include_dismissed=True)
        assert hidden.isdisjoint(n.item_id for n in bobs)
        assert oid in {n.item_id for n in visible_notices(store, "p2", reader=bob)}

        # Dave, in no team and no org, sees nothing at all.
        dave = graph.reader("p4")
        assert questions_for(store, person_id="p4", reader=dave, context=context) == []
        assert briefed(dave) == []
        assert searched(dave, question) == set() and searched(dave, org_question) == set()
        assert store.list_notices("p4", include_dismissed=True) == []

        # Neither may confirm or reject F for Q; an absent question is NotFound.
        for person_id in ("p2", "p4"):
            for act in (confirm_answer, reject_answer):
                with pytest.raises(NotAuthorised):
                    act(store, qid, fid, person_id=person_id, context=context, actor=person_id)
        with pytest.raises(NotFound):
            confirm_answer(store, new_item_id(), fid, person_id="p2", context=context, actor="p2")
        refused = [
            (event.action, event.actor)
            for event in store.query_audit(item_id=qid)
            if event.action.startswith("refused_")
        ]
        assert refused == [
            (f"refused_{act}_answer", person_id)
            for person_id in ("p2", "p4")
            for act in ("confirm", "reject")
        ]

        # Carol, moved out of team:platform, asked Q and no longer sees it or may confirm.
        moved = _without_teams("p3")
        away = question_context(clock, owners=_deploys("p1"), graph=moved)
        reader = moved.reader("p3")
        assert questions_for(store, person_id="p3", reader=reader, context=away) == []
        assert qid not in briefed(reader)
        assert hidden.isdisjoint(searched(reader, question))
        # The notice that F was proposed for Q is no longer shown to her, nor counted, though
        # it is kept: back in the team she sees it again (ruling T13-1).
        assert hidden.isdisjoint(n.item_id for n in visible_notices(store, "p3", reader=reader))
        assert qid in {n.item_id for n in store.list_notices("p3")}
        with pytest.raises(NotAuthorised):
            confirm_answer(store, qid, fid, person_id="p3", context=away, actor="p3")
        assert _stored(store, qid).status is Status.ACTIVE and _proposals(store, qid) == [fid]
        assert qid in {n.item_id for n in visible_notices(store, "p3", reader=carol)}
        # Back in the team, her confirm closes it: the refusal was her move's.
        closed = confirm_answer(store, qid, fid, person_id="p3", context=context, actor="p3")
        assert closed.status is Status.ANSWERED

    def test_a_notice_about_a_question_never_reaches_a_non_reader(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        # Bob (finance) is listed first for the topic, then alice.
        context = question_context(clock, owners=_deploys("p2", "p1"))
        bobs = store.list_notices("p2", include_dismissed=True)
        asked = _opened(
            store, context, "When is the platform deploys window?", asker=CAROL, scope=PLATFORM
        )
        assert asked.assigned_expert == "p1"
        qid = asked.id
        assert qid is not None
        alices = store.list_notices("p1")
        assert [n.item_id for n in alices if n.kind is NoticeKind.QUESTION_ASSIGNED] == [qid]
        assert store.list_notices("p2", include_dismissed=True) == bobs
        skipped = [e.related_id for e in store.query_audit() if e.action == "expert_skipped"]
        assert skipped == ["p2"]

        # An agent for dave asks in team:platform: refused before any screen call, whether
        # its reader holds only dave's scopes or the team's too.
        screen = FakeCompleter([])
        counts = store.counts_by_status()
        bound = Reader(person_id="p4", scopes=frozenset({str(PLATFORM)}))
        for reader in (graph.reader("p4"), bound):
            with pytest.raises(NotAuthorised):
                _ask(
                    store,
                    context,
                    "Who owns the platform deploys runbook?",
                    asker=DAVE,
                    scope=PLATFORM,
                    reader=reader,
                    screen=screen,
                )
        assert screen.prompts == [] and store.counts_by_status() == counts
        refused = [(e.item_id, e.actor) for e in store.query_audit() if e.action == "refused_ask"]
        assert refused == [(None, "p4"), (None, "p4")]

        # Bob reads org:acme: with his own reader he asks there (the positive control). An
        # agent of his bound to team:finance does not read it: its ask is refused by the
        # reader alone, before any screen call.
        org_question = "Who signs off acme deploys?"
        assert _opened(store, context, "Who owns acme deploys?", asker=BOB, scope=ACME).id
        counts = store.counts_by_status()
        bound_to_finance = Reader(person_id="p2", scopes=frozenset({str(FINANCE)}))
        with pytest.raises(NotAuthorised):
            _ask(
                store,
                context,
                org_question,
                asker=BOB,
                scope=ACME,
                reader=bound_to_finance,
                screen=screen,
            )
        assert screen.prompts == [] and store.counts_by_status() == counts
        refused = [(e.item_id, e.actor) for e in store.query_audit() if e.action == "refused_ask"]
        assert refused == [(None, "p4"), (None, "p4"), (None, "p2")]

        # Alice's fact is proposed for two of carol's questions; past the window, alice, their
        # expert, confirms each.
        second = _opened(
            store, context, "Who signs off platform deploys?", asker=CAROL, scope=PLATFORM
        ).id
        assert second is not None
        claim = "Platform deploys are signed off by alice."
        fid = _fact(store, context, claim, scope=PLATFORM, author=ALICE).core.id
        for question_id in (qid, second):
            propose(store, question_id, fid, now=clock.now)
        clock.tick(days=3, minutes=1)

        def answered_notices() -> list[str | None]:
            notices = store.list_notices("p3", include_dismissed=True)
            return [n.item_id for n in notices if n.kind is NoticeKind.QUESTION_ANSWERED]

        # The positive control: while carol reads the scope, she is told Q was answered.
        confirm_answer(store, qid, fid, person_id="p1", context=context, actor="p1")
        assert answered_notices() == [qid]
        # Once she has left team:platform, answering her second question tells her nothing.
        away = question_context(clock, owners=_deploys("p2", "p1"), graph=_without_teams("p3"))
        closed = confirm_answer(store, second, fid, person_id="p1", context=away, actor="p1")
        assert closed.status is Status.ANSWERED
        assert answered_notices() == [qid]

    def test_a_narrower_item_never_answers_and_an_answer_is_named_only_to_readers(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:
        graph = team_graph()
        org_question = "Who signs off acme deploys?"
        platform_question = "When is the platform deploys window?"
        wide = "Acme deploys are signed off on Tuesday, in the platform deploys window."
        narrow = "Platform deploys are signed off by alice."
        answers = {(org_question, wide): 0.9, (platform_question, wide): 0.9}
        answers[(org_question, narrow)] = 0.9
        context = question_context(clock, owners=_deploys("p1"), scripted=Scripted(answers=answers))
        oid = _opened(store, context, org_question, asker=BOB, scope=ACME).id
        qid = _opened(store, context, platform_question, asker=CAROL, scope=PLATFORM).id
        assert oid is not None and qid is not None
        clock.tick(hours=1)

        # The positive control: carol's org fact, as wide as O and wider than Q, is
        # proposed for both.
        org_fact = _fact(store, context, wide, scope=ACME, author=CAROL)
        assert _proposals(store, oid) == [org_fact.core.id]
        assert _proposals(store, qid) == [org_fact.core.id]
        # Alice's platform fact, narrower than O, is never proposed for it: it is flagged,
        # and its author, a reader, asked for a wider copy.
        platform_fact = _fact(store, context, narrow, scope=PLATFORM, author=ALICE)
        assert _proposals(store, oid) == [org_fact.core.id]
        assert WIDER_CONFLICT in platform_fact.flags
        alices = store.list_notices("p1")
        wider = [n.item_id for n in alices if n.kind is NoticeKind.WIDER_CONFLICT]
        assert platform_fact.core.id in wider
        bobs = store.list_notices("p2", include_dismissed=True)
        assert platform_fact.core.id not in {n.item_id for n in bobs}

        # Carol confirms the org fact for Q: it is named as Q's answer only to Q's readers.
        confirm_answer(store, qid, org_fact.core.id, person_id="p3", context=context, actor="p3")
        answer = _stored(store, org_fact.core.id)
        for person_id in ("p1", "p3"):
            named = answered_questions(store, answer, reader=graph.reader(person_id), scope=None)
            assert [each.id for each in named] == [qid]
        for person_id in ("p2", "p4"):
            reader = graph.reader(person_id)
            assert answered_questions(store, answer, reader=reader, scope=None) == []
        # Bob reads the org fact itself, and is served it naming no answered question.
        cited = kb_search(store, reader=graph.reader("p2"), query=wide)
        [citation] = [c for c in cited if c.id == org_fact.core.id]
        assert citation.answers == []

    def test_each_question_listing_re_reads_through_its_reader_alone(
        self,
        store: Store,
        seeded: Seeded,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finance, platform = _listed_questions(store)
        # Every listing ignores the scopes it is given, so no scope filter stands in the
        # store's query: only each listing's re-read through its reader.
        original = store.list_questions

        def unfiltered(*, scopes: Sequence[str] | None, **rest: Any) -> list[Item]:
            return original(scopes=None, **rest)

        monkeypatch.setattr(store, "list_questions", unfiltered)
        # The positive control: an unrestricted reader is shown both, on every listing.
        both = sorted([finance, platform])
        assert _question_listings(store, SOLO, clock) == [both, both, both]
        bob = team_graph().reader("p2")
        assert _question_listings(store, bob, clock) == [[finance], [finance], [finance]]

    def test_each_question_listing_filters_by_the_readers_scopes_alone(
        self,
        store: Store,
        seeded: Seeded,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finance, platform = _listed_questions(store)
        # Every read by id is unrestricted, so no re-read stands: only the scopes each
        # listing passes to the store's query.
        asked: list[Sequence[str] | None] = []
        listing, getting = store.list_questions, store.get

        def recorded(*, scopes: Sequence[str] | None, **rest: Any) -> list[Item]:
            asked.append(scopes)
            return listing(scopes=scopes, **rest)

        def unrestricted(item_id: str, reader: Reader) -> Item | None:
            return getting(item_id, SOLO)

        monkeypatch.setattr(store, "list_questions", recorded)
        monkeypatch.setattr(store, "get", unrestricted)
        # The positive control: an unrestricted reader is shown both, on every listing.
        both = sorted([finance, platform])
        assert _question_listings(store, SOLO, clock) == [both, both, both]
        assert asked == [None, None, None]
        asked.clear()
        bob = team_graph().reader("p2")
        assert bob.scopes is not None
        assert _question_listings(store, bob, clock) == [[finance], [finance], [finance]]
        assert asked == [sorted(bob.scopes)] * 3

    def test_a_notice_naming_no_item_is_shown_only_as_a_co_contributor_notice(
        self, store: Store, seeded: Seeded, clock: FakeClock
    ) -> None:  # Ruling T13-1
        bob = team_graph().reader("p2")
        co_contributor = seeded.notices["p2"]
        assert (co_contributor.kind, co_contributor.item_id) == (NoticeKind.CO_CONTRIBUTOR, None)
        # The positive control: bob's own co-contributor notice, naming no item, is shown.
        assert visible_notices(store, "p2", reader=bob) == [co_contributor]
        # A notice of any other kind that names no item is hidden, though it is stored.
        entry = Source(
            type="session", link="session://bob/2", excerpt="ledger", captured_at=clock.now
        )
        itemless = [
            notice_for_source(entry, kind=kind, recipient="p2", item_id=None, now=clock.now)
            for kind in NoticeKind
            if kind is not NoticeKind.CO_CONTRIBUTOR
        ]
        for notice in itemless:
            store.put_notice(notice, actor="test")
        stored = {notice.id for notice in store.list_notices("p2")}
        assert {notice.id for notice in itemless} <= stored
        assert visible_notices(store, "p2", reader=bob) == [co_contributor]

    # --- team sources and the notifier ---------------------------------------------------

    def test_team_source_candidates_reach_only_their_reviewers(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        """In `seed_team` only the source's reviewers read its scope, so at the store this
        pins scope reading; that a reader of the scope who is no reviewer sees nothing is a
        server rule, pinned by the server's leak suite."""
        config = source_config()
        opted_in(store, config)
        document = meeting(("Priya Shah", "Rollbacks need two approvals."))
        run = harvest_source(
            store,
            config,
            FakeConnector([document]),
            models=MODELS,
            roles=team_roles(),
            pipeline=PipelineConfig(),
            graph=graph_of(store),
            now=clock(),
        )
        assert run.stopped is None

        def reader(person_id: str) -> Reader:
            return graph_of(store).reader(person_id)

        def ids(person_id: str) -> list[str]:
            queued = store.list_candidates(
                None, harvester_ids=["source:standup"], reader=reader(person_id)
            )
            return _ids(queued)

        # The positive control: the owner and the delegate, who read the source's scope,
        # list the candidate; a reader of another team and a reader of no team do not.
        [item_id] = ids("p1")
        assert ids("p3") == [item_id]
        assert ids("p2") == [] and ids("p4") == []
        # A candidate is served to no one, not even the source's readers. Never "== []":
        # p1 reads the seed's active decisions, which FakeEmbedder may rank for any query.
        query = "rollbacks approvals"
        for person_id in ("p1", "p2", "p3", "p4"):
            assert item_id not in _served(store, reader(person_id), query, now=clock.now)

        # Accepted by the delegate, as the server calls it.
        context = dataclasses.replace(_context(clock), sources=[config], models=MODELS)
        report = review.accept(
            store,
            [item_id],
            reviewer="p3",
            approver="p3",
            actor="p3",
            include_flagged=False,
            context=context,
            harvester_ids=["source:standup"],
            reader=reader("p3"),
        )
        assert [(r.id, r.outcome) for r in report.written] == [(item_id, WriteOutcome.WRITTEN)]
        # The positive control: the source's readers are now served it.
        for person_id in ("p1", "p3"):
            searched = kb_search(store, reader=reader(person_id), query=query, k=SEARCH_MAX)
            assert item_id in {citation.id for citation in searched}
        # Bob reads another team and dave none: neither is served it, by any serving call.
        for person_id in ("p2", "p4"):
            assert item_id not in _served(store, reader(person_id), query, now=clock.now)
            assert store.get(item_id, reader(person_id)) is None
            brief = kb_brief(store, reader=reader(person_id), now=clock.now)
            assert item_id not in brief.model_dump_json()

    def test_messages_and_dispute_threads_go_only_to_current_readers(  # Review Focus 1
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        """The spec's note on dispute threads: a thread is its dispute's current readers, and
        a message about an item goes only to someone who reads the item when it is sent."""
        approval = Approval(approver="p1", approved_at=clock.now)
        a = make_item(
            Status.ACTIVE,
            claim="Platform rollbacks need one approval.",
            scope=PLATFORM,
            author=ALICE,
            approval=approval,
        )
        # Bob is the linked author of a team-source item in a scope he does not read.
        linked_bob = Author(person_id="p2", display_name="Bob", harvester_id="source:standup")
        b = make_item(
            Status.ACTIVE,
            claim="Platform rollbacks need two approvals.",
            scope=PLATFORM,
            author=linked_bob,
            approval=approval,
        )
        store.insert([a, b], actor="seed")
        a, b = _stored(store, a.core.id), _stored(store, b.core.id)
        ab = open_or_join(store, a, b, context=_context(clock), actor="t")
        notice = notify(store, a, NoticeKind.CONTESTED, "p3")
        enqueue_notices(store, now=clock(), actor="t")
        # Carol leaves team:platform after her notice's message is queued, before delivery.
        carol = store.get_person("p3")
        assert carol is not None
        store.put_person(carol.replace(teams=[]), actor="test")
        enqueue_dispute_threads(store, graph=graph_of(store), now=clock(), actor="t")
        transport = FakeTransport()
        deliver(store, transport, clock())

        def message(sent: Sent) -> OutboxMessage:
            stored = store.get_message(sent.key)
            assert stored is not None
            return stored

        # The positive control: the dispute's thread is alice alone, and bob still gets what
        # the seed entitles him to: his co-contributor notice and the finance thread.
        [thread] = [s for s in transport.sent if message(s).dispute_id == ab.id]
        assert thread.recipients == ["p1"]
        bobs = [s for s in transport.sent if s.recipients == ["p2"]]
        assert [s for s in bobs if message(s).notice_id == seeded.notices["p2"].id]
        assert [s for s in bobs if message(s).dispute_id == seeded.disputes["finance"].id]
        # Neither bob, a linked author who cannot read the scope, nor carol, who left it,
        # nor dave is sent the thread or carol's notice.
        about_a = [
            s
            for s in transport.sent
            if message(s).dispute_id == ab.id or message(s).notice_id == notice.id
        ]
        assert about_a == [thread]
        assert all({"p2", "p3", "p4"}.isdisjoint(sent.recipients) for sent in about_a)
        for sent in transport.sent:
            if "p2" in sent.recipients:
                assert message(sent).item_id != a.core.id
                assert a.core.id not in message(sent).included
        # Every message reaches only readers of every item it names.
        graph = graph_of(store)
        for sent in transport.sent:
            stored = message(sent)
            named = [*stored.included, *([stored.item_id] if stored.item_id else [])]
            for recipient in sent.recipients:
                for item_id in named:
                    assert store.get(item_id, graph.reader(recipient)) is not None
        [cancelled] = store.list_messages(notice_id=notice.id)
        assert cancelled.state is MessageState.CANCELLED

        # A notice whose recipient lost the scope before the enqueue gets no message (ruling
        # T13-1); post_notice would refuse it now, so it is put straight into the store.
        late = notice_for_item(a, kind=NoticeKind.HELD, recipient="p3", now=clock())
        store.put_notice(late, actor="test")
        enqueue_notices(store, now=clock(), actor="t")
        assert store.list_messages(notice_id=late.id) == []

        # The positive control for both: once carol reads the scope again, the late notice
        # gets its message, and the cancelled one is announced again, to her alone, only a
        # day after its last message was created (ruling T10-1).
        store.put_person(carol, actor="test")
        enqueue_notices(store, now=clock(), actor="t")
        assert [m.recipients for m in store.list_messages(notice_id=late.id)] == [["p3"]]
        assert store.list_messages(notice_id=notice.id) == [cancelled]
        clock.tick(seconds=int(PROPOSAL_RESEND_AFTER.total_seconds()))
        enqueue_notices(store, now=clock(), actor="t")
        again = [m for m in store.list_messages(notice_id=notice.id) if m.id != cancelled.id]
        assert [(m.recipients, m.state) for m in again] == [(["p3"], MessageState.PENDING)]

    # --- erasure reports (spec Erasure > Who may erase; Review Focus 4) ------------------

    def test_a_readers_erasure_report_shows_the_claim(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        platform = seeded.members["platform"][0]
        report = _forgotten(store, platform.core.id, person_id="p1", context=_context(clock))
        [view] = report.items
        assert view.shown and view.claim == platform.core.claim

    def test_a_self_erasure_report_hides_what_its_runner_cannot_read(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        # Dave wrote a platform item, approved by alice, in a team he is not in; carol, a
        # reader, merged a copy into it, so it has one co-contributor.
        daves = seeded.members["platform"][1]
        merge_copy(store, daves, CAROL, at=clock.now)
        report = _erased(store, "p4", runner="p4", context=_context(clock))
        dumped = report.model_dump_json()
        leaked = any(text in dumped for text in OUTSIDE)
        assert not leaked
        [view] = [v for v in report.items if v.item_id == daves.core.id]
        assert view.shown is False and view.co_contributor_count == 1
        assert store.get(daves.core.id, SOLO) is None

    def test_an_admins_erasure_report_holds_ids_and_counts_only(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        # Root, an admin in no team, erases alice, whose items are in person:p1 and
        # team:platform. Carol merged a copy into the platform one; alice holds a candidate
        # in her own queue; and a Slack reply alice was kept, citing her platform item, could
        # not be deleted.
        mine, platform = seeded.items["person:p1"], seeded.members["platform"][0]
        merge_copy(store, platform, CAROL, at=clock.now)
        queued = make_item(
            Status.CANDIDATE, claim="Alice queued a platform rollback note.", author=ALICE
        )
        store.put_candidate(queued)
        reply = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.APP_REPLY,
            recipients=["p1"],
            item_id=platform.core.id,
            state=MessageState.UNDELETABLE,
            created_at=clock.now,
            not_before=clock.now,
            transport_ref=KEPT_REF,
            named_scopes=[str(PLATFORM)],
        )
        store.put_message(reply, actor="seed")
        report = _erased(store, "p1", runner="p0", context=_context(clock))
        dumped = report.model_dump_json()
        claims = (mine.core.claim, platform.core.claim, queued.core.claim)
        refs = (KEPT_REF, KEPT_REF.split(":")[1])  # the ref, and its channel id alone
        leaked = any(text in dumped for text in (*claims, "person:p1", *refs, *OUTSIDE))
        assert not leaked
        hers = sorted(_ids([mine, platform, queued]))
        assert sorted(view.item_id for view in report.items) == hers
        assert all(not view.shown for view in report.items)
        # An admin is never shown someone's review queue.
        [candidate] = [v for v in report.items if v.item_id == queued.core.id]
        assert candidate.shown is False
        [counted] = [v for v in report.items if v.item_id == platform.core.id]
        assert counted.co_contributor_count == 1
        # The positive control: the reply is listed, by id and state alone.
        [line] = [m for m in report.messages if m.id == reply.id]
        assert line.state is MessageState.UNDELETABLE
        assert all(m.ref is None for m in report.messages)

    def test_a_merged_ids_target_is_named_only_to_a_reader(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        target = seeded.items["team:platform"]
        carols = merge_copy(store, target, CAROL, at=clock.now)
        daves = merge_copy(store, target, DAVE, at=clock.now)
        context = _context(clock)
        # The positive control: carol, a reader of the target, is told where hers went.
        shown = _forgotten(store, carols, person_id="p3", context=context)
        [view] = shown.items
        assert (view.shown, view.merged_into, view.scope) == (True, target.core.id, str(PLATFORM))
        assert shown.summary is not None and shown.summary.merged_into == target.core.id
        # Dave, who reads no team, erases his own entry and is told neither.
        hidden = _forgotten(store, daves, person_id="p4", context=context)
        dumped = hidden.model_dump_json()
        leaked = any(text in dumped for text in (target.core.id, *OUTSIDE))
        assert not leaked
        [view] = hidden.items
        assert (view.item_id, view.shown) == (daves, False)
        assert hidden.summary is not None and hidden.summary.merged

    @pytest.mark.parametrize(("runner", "restores"), [("p0", False), ("p3", True)])
    def test_restored_and_rerouted_ids_are_named_only_to_a_reader(
        self, store: Store, clock: FakeClock, seeded: Seeded, runner: str, restores: bool
    ) -> None:
        # An older platform push the org item (carol's) supersedes, built as
        # test_cross_scope_acts_change_only_the_narrower_item builds one.
        org = seeded.items["org:acme"]
        clock.tick(hours=1)
        older = _push(
            store,
            seeded,
            _context(clock, _Labels({org.core.claim: ClassifyLabel.SUPERSEDES})),
            approver="p1",
            claim="Platform deploys needed a change ticket from March.",
            scope=PLATFORM,
            valid_from=T0 - timedelta(days=1),
        )
        assert older.outcome is WriteOutcome.WRITTEN
        assert _stored(store, older.id).status is Status.SUPERSEDED
        context = _context(clock)
        restored: list[str]
        if runner == "p0":
            # Root, who reads no scope, erases carol.
            report = _erased(store, "p3", runner="p0", context=context)
            assert report.person is not None
            restored = report.person.restored
        else:
            # Carol, its author and a reader of both scopes, forgets the org item.
            report = _forgotten(store, org.core.id, person_id="p3", context=context)
            assert report.summary is not None
            restored = report.summary.restored
        named = older.id in report.model_dump_json()
        assert named is restores
        # Either way the platform item was restored; only a reader of its scope is told so.
        assert _stored(store, older.id).status is not Status.SUPERSEDED
        assert restored == ([older.id] if restores else [])

    @pytest.mark.parametrize(("runner", "counted"), [("p0", 0), ("p1", 1)])
    def test_rerouted_disputes_are_counted_only_for_a_reader(
        self, store: Store, clock: FakeClock, seeded: Seeded, runner: str, counted: int
    ) -> None:
        # The seeded platform dispute closes when alice's member goes, so a second one, over
        # two of carol's platform items, is owned by alice and routed to carol once alice is
        # erased. Root reads no scope; alice reads team:platform.
        approval = Approval(approver="p3", approved_at=clock.now)
        pair = [
            make_item(Status.DISPUTED, claim=claim, scope=PLATFORM, author=CAROL, approval=approval)
            for claim in ("Platform deploys freeze at noon.", "Platform deploys freeze at dusk.")
        ]
        store.insert(pair, actor="seed")
        dispute = make_dispute(_ids(pair), scope=str(PLATFORM), owner="p1", opened_at=clock.now)
        store.open_dispute(dispute, actor="seed")
        context = dataclasses.replace(_context(clock), owners=_deploys("p1", "p3"))
        report = _erased(store, "p1", runner=runner, context=context)
        if runner == "p0":
            dumped = report.model_dump_json()
            leaked = any(text in dumped for text in (dispute.id, str(PLATFORM)))
            assert not leaked
        # The positive control: it was rerouted, whoever ran the erasure.
        rerouted = store.get_dispute(dispute.id)
        assert rerouted is not None and rerouted.owner == "p3"
        assert report.person is not None and report.person.disputes_rerouted == counted

    def test_the_later_read_tells_a_stranger_nothing(
        self, store: Store, clock: FakeClock, seeded: Seeded
    ) -> None:
        mine = seeded.items["person:p1"]
        context = _context(clock)
        enqueue_notices(store, now=clock(), actor="test")
        [message] = store.list_messages(names_item=mine.core.id)
        _forgotten(store, mine.core.id, person_id="p1", context=context)
        # The positive control: alice, its eraser, reads its message again.
        later = erasure_status(
            store,
            item_ids=[mine.core.id],
            person_id="p1",
            reader=context.graph.reader("p1"),
            context=context,
            actor="p1",
        )
        assert [line.id for line in later] == [message.id]
        # Bob is refused alike whether the id was erased or never existed.
        for item_id in (mine.core.id, new_item_id()):
            with pytest.raises(NotAuthorised):
                erasure_status(
                    store,
                    item_ids=[item_id],
                    person_id="p2",
                    reader=context.graph.reader("p2"),
                    context=context,
                    actor="p2",
                )

    # --- the plain-file export -------------------------------------------------------------

    def test_a_scope_export_holds_no_other_scopes_text(
        self, store: Store, seeded: Seeded, clock: FakeClock, tmp_path: Path
    ) -> None:
        linker, daves = seeded.members["platform"]
        org, finance = seeded.items["org:acme"], seeded.items["team:finance"]
        store.link(linker.core.id, LinkType.SUPERSEDED_BY, org.core.id, actor="test")
        store.link(linker.core.id, LinkType.RELATED, daves.core.id, actor="test")
        # An active platform question whose proposals hold the org item and dave's member,
        # as matching proposes a wider scope's answer.
        question = make_question("When is the platform freeze?", status=Status.ACTIVE)
        store.insert([question], actor="seed")
        proposals = QuestionState(proposed_answers=[org.core.id, daves.core.id])
        store.update_question(question.core.id, proposals, actor="test")
        out = tmp_path / "out"
        reader = team_graph().reader("p1")
        write_fallback(store, out, reader=reader, scopes=None, now=clock.now)

        def under(directory: Path) -> bytes:
            return b"".join(
                path.read_bytes() for path in sorted(directory.rglob("*")) if path.is_file()
            )

        def parsed(item: Item) -> Item:
            name = f"{safe_name(item.core.id)}.md"
            return parse_item((out / "scopes/team/platform/items" / name).read_text())

        platform = under(out / "scopes/team/platform")
        # Positive control: the probe reads the platform files, which hold its claim. Every
        # leak probe is a boolean, computed before any equality over the files.
        shown = linker.core.claim.encode() in platform
        assert shown
        probes = [org.core.id, org.core.claim, "Finance", finance.core.id, "release branch"]
        # Each probe is text the fixture holds: the org item and p1's person item are in
        # this export's other directories, and "Finance" is the finance claim's.
        everywhere = under(out)
        held_elsewhere = [org.core.id, org.core.claim, "release branch"]
        elsewhere = all(text.encode() in everywhere for text in held_elsewhere)
        assert elsewhere and "Finance" in finance.core.claim
        leaked = any(text.encode() in platform for text in probes)
        assert not leaked
        acme = under(out / "scopes/org/acme")
        platform_ids = [linker.core.id, daves.core.id, question.core.id]
        acme_probes = [*platform_ids, "Tuesday", "Thursday"]
        # Positive controls: the org claim is in the acme files, and every acme probe is in
        # the platform files.
        shown_in_acme = org.core.claim.encode() in acme
        in_platform = all(text.encode() in platform for text in acme_probes)
        assert shown_in_acme and in_platform
        leaked_into_acme = any(text.encode() in acme for text in acme_probes)
        assert not leaked_into_acme
        # The same-scope link and proposal are kept; the cross-scope ones are cut.
        assert parsed(linker).links == [Link(type=LinkType.RELATED, to_id=daves.core.id)]
        state = parsed(question).question_state
        assert state is not None
        assert state.proposed_answers == [daves.core.id]
