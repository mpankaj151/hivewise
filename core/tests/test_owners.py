"""owners.toml, routing to a listed expert, then the sole reader, then the top author, and
the expert order a question escalates through."""

import itertools
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hivewise_core.errors import ConfigError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.owners import OwnersEntry, OwnersFile, Routing, expert_order, route
from hivewise_core.records import Person
from hivewise_core.schema import Author, Item, Scope, Status
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import (
    ALICE,
    ALICE_PERSON,
    BOB,
    BOB_PERSON,
    FakeClock,
    make_item,
    team_graph,
)
from hivewise_core.testing.questions import make_question
from hivewise_sqlite.store import SqliteStore

CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
CAROL_PERSON = Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")
PLATFORM_SCOPE = Scope(kind="team", id="platform")
_CLAIMS = itertools.count()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Store]:
    embedder = FakeEmbedder(dimension=64)
    if request.param == "memory":
        yield MemoryStore(embedder, clock=clock)
        return
    sqlite = SqliteStore(":memory:", embedder, clock=clock)
    yield sqlite
    sqlite.close()


def _write(store: Store, n: int, **core_overrides: Any) -> list[Item]:
    """n distinct active items, written as ingest would."""
    items = [
        make_item(Status.ACTIVE, claim=f"Claim number {next(_CLAIMS)}.", **core_overrides)
        for _ in range(n)
    ]
    store.insert(items, actor="ingest")
    return items


# --- owners.toml ----------------------------------------------------------------------------


def test_owners_file_patterns_order_and_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "owners.toml"
    path.write_text(
        "[[owners]]\n"
        'topic = "deploy*"\n'
        'experts = ["p1", "p2"]\n'
        "\n"
        "[[owners]]\n"
        'topic = "Deploys"\n'
        'experts = ["p3", "p1"]\n'
        "\n"
        "[[owners]]\n"
        'topic = "billing"\n'
        'experts = ["p4"]\n'
    )
    owners = OwnersFile.load(path)
    assert owners.entries == [
        OwnersEntry(topic="deploy*", experts=["p1", "p2"]),
        OwnersEntry(topic="Deploys", experts=["p3", "p1"]),
        OwnersEntry(topic="billing", experts=["p4"]),
    ]
    # Patterns match case-folded; matching entries contribute in entry order, each expert once.
    assert owners.experts_for(["DEPLOYS"]) == ["p1", "p2", "p3"]
    assert owners.experts_for(["deploy-train"]) == ["p1", "p2"]
    # The first matching entry comes first, whichever topic it matched.
    assert owners.experts_for(["billing", "deploy-train"]) == ["p1", "p2", "p4"]
    assert owners.experts_for(["retention"]) == []
    assert owners.experts_for([]) == []
    missing = OwnersFile.load(tmp_path / "absent.toml")
    assert missing == OwnersFile.empty()
    assert missing.entries == [] and missing.experts_for(["deploys"]) == []


@pytest.mark.parametrize(
    ("text", "error_type"),
    [
        ('[[owners]]\ntopic = "AKIA0000000000FAKE\n', "TOMLDecodeError"),
        ('[[owners]]\ntopic = "AKIA0000000000FAKE"\nexperts = "p1"\n', "ValidationError"),
        ('[[owner]]\ntopic = "AKIA0000000000FAKE"\nexperts = ["p1"]\n', "ValidationError"),
        (b'[[owners]]\ntopic = "\xff"\nexperts = ["p1"]\n', "UnicodeDecodeError"),
    ],
    ids=["bad_toml", "experts_not_a_list", "unknown_table", "not_utf8"],
)
def test_a_malformed_owners_file_names_only_the_path_and_the_error_type(
    tmp_path: Path, text: str | bytes, error_type: str
) -> None:
    path = tmp_path / "owners.toml"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    with pytest.raises(ConfigError) as excinfo:
        OwnersFile.load(path)
    assert str(excinfo.value) == f"{path}: {error_type}"


# --- routing --------------------------------------------------------------------------------


def test_route_skips_ineligible_experts_then_falls_to_top_author_then_none(store: Store) -> None:
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, CAROL_PERSON])
    # p2 cannot read team:platform.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploy*", experts=["p2"])])
    _write(store, 3, author=ALICE, topics=["billing"], scope=PLATFORM_SCOPE)
    _write(store, 1, author=CAROL, topics=["deploy"], scope=PLATFORM_SCOPE)
    r = route(
        topics=["deploy"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=owners,
        graph=g,
        store=store,
    )
    # p1 wrote more items in the scope, none on the topic.
    assert r == Routing(owner="p3", skipped=["p2"])
    for topics in (["retention"], []):  # no reader has an on-topic item
        r = route(
            topics=topics,
            scope="team:platform",
            item_scopes=["team:platform"],
            owners=owners,
            graph=g,
            store=store,
        )
        assert r.owner is None


def test_route_takes_the_first_expert_who_reads_every_item_scope(store: Store) -> None:
    root = Person(person_id="p9", display_name="Root", teams=["platform", "finance"], org="acme")
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, CAROL_PERSON, root])
    owners = OwnersFile(
        entries=[
            OwnersEntry(topic="deploy*", experts=["p2", "zed", "p3"]),
            OwnersEntry(topic="deploys", experts=["p1", "p9"]),
        ]
    )
    _write(store, 2, author=ALICE, topics=["deploys"], scope=PLATFORM_SCOPE)
    one_scope = route(
        topics=["deploys"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=owners,
        graph=g,
        store=store,
    )
    assert one_scope == Routing(owner="p3", skipped=["p2", "zed"])
    # An expert must read the scope of every item the assignment includes.
    both_scopes = route(
        topics=["deploys"],
        scope="team:platform",
        item_scopes=["team:platform", "team:finance"],
        owners=owners,
        graph=g,
        store=store,
    )
    assert both_scopes == Routing(owner="p9", skipped=["p2", "zed", "p3", "p1"])


def test_top_author_counts_live_on_topic_items_of_readers_in_the_scope_ties_by_id(
    store: Store,
) -> None:
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, CAROL_PERSON])
    _write(store, 1, author=ALICE, topics=["deploys"], scope=PLATFORM_SCOPE)
    _, superseded = _write(store, 2, author=CAROL, topics=["deploys", "ci"], scope=PLATFORM_SCOPE)
    store.update_state(superseded.core.id, status=Status.SUPERSEDED, actor="ingest")
    _write(store, 2, author=CAROL, topics=["deploys"], scope=Scope(kind="org", id="acme"))
    _write(store, 3, author=BOB, topics=["deploys"], scope=PLATFORM_SCOPE)  # p2 is no reader

    def owner(topics: list[str]) -> str | None:
        return route(
            topics=topics,
            scope="team:platform",
            item_scopes=["team:platform"],
            owners=OwnersFile.empty(),
            graph=g,
            store=store,
        ).owner

    # One live team:platform item each for p1 and p3: the tie goes to the lower person id.
    assert owner(["deploys"]) == "p1"
    # Sharing one topic is enough: p3's live item is the only one on "ci".
    assert owner(["ci", "retention"]) == "p3"


def test_person_scope_routes_to_the_person(store: Store) -> None:
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON], extra={"p2": ["person:p1"]})
    owners = OwnersFile(entries=[OwnersEntry(topic="*", experts=["p2"])])
    _write(store, 3, author=BOB, topics=["deploys"], scope=Scope(kind="person", id="p1"))
    r = route(
        topics=["deploys"],
        scope="person:p1",
        item_scopes=["person:p1"],
        owners=owners,
        graph=g,
        store=store,
    )
    # The person owns their own scope, ahead of a listed expert, another reader and top author.
    assert r == Routing(owner="p1", skipped=[])
    empty = route(
        topics=[],
        scope="person:p1",
        item_scopes=["person:p1"],
        owners=OwnersFile.empty(),
        graph=g,
        store=store,
    )
    assert empty.owner == "p1"


def test_person_scope_with_an_extra_reader_routes_to_that_reader(store: Store) -> None:
    g = ScopeGraph.from_persons(
        [Person(person_id="solo", display_name="solo")], extra={"solo": ["person:alice"]}
    )
    alice = route(
        topics=[],
        scope="person:alice",
        item_scopes=["person:alice"],
        owners=OwnersFile.empty(),
        graph=g,
        store=store,
    )
    assert alice.owner == "solo"
    nobody = route(
        topics=[],
        scope="person:nobody",
        item_scopes=["person:nobody"],
        owners=OwnersFile.empty(),
        graph=g,
        store=store,
    )
    assert nobody.owner is None


def test_person_scope_with_two_readers_besides_an_absent_person_has_no_owner(
    store: Store,
) -> None:
    g = ScopeGraph.from_persons(
        [ALICE_PERSON, BOB_PERSON], extra={"p1": ["person:gone"], "p2": ["person:gone"]}
    )
    r = route(
        topics=[],
        scope="person:gone",
        item_scopes=["person:gone"],
        owners=OwnersFile.empty(),
        graph=g,
        store=store,
    )
    assert r.owner is None


def test_a_scope_with_one_reader_routes_to_that_reader_when_no_expert_is_eligible(
    store: Store,
) -> None:
    g = ScopeGraph.from_persons([Person(person_id="solo", display_name="solo", teams=["platform"])])
    r = route(
        topics=[],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=OwnersFile.empty(),
        graph=g,
        store=store,
    )
    assert r.owner == "solo"
    # A listed expert who cannot read the scope is skipped before the sole reader is chosen.
    owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p2"])])
    _write(store, 1, author=ALICE, topics=["deploys"], scope=PLATFORM_SCOPE)
    listed = route(
        topics=["deploys"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=owners,
        graph=g,
        store=store,
    )
    assert listed == Routing(owner="solo", skipped=["p2"])


def test_expert_order_lists_eligible_experts_then_the_fallback(store: Store) -> None:
    g = team_graph()  # p1 and p3 read team:platform; p2 reads team:finance

    def order(owners: OwnersFile, scope: str = "team:platform") -> list[str]:
        return expert_order(
            topics=["deploys"],
            scope=scope,
            item_scopes=[scope],
            owners=owners,
            graph=g,
            store=store,
        )

    listed = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p2", "p3", "p1"])])
    # p2 cannot read the scope; two readers and no author on the topic, so no fallback.
    assert order(listed) == ["p3", "p1"]
    owner = route(
        topics=["deploys"],
        scope="team:platform",
        item_scopes=["team:platform"],
        owners=listed,
        graph=g,
        store=store,
    ).owner
    assert owner == order(listed)[0] == "p3"

    # A question is no authorship: p1's question on the topic does not outweigh p3's one fact,
    # though a tie would go to p1, the lower id.
    store.insert([make_question(status=Status.ACTIVE)], actor="ingest")
    assert order(OwnersFile.empty()) == []
    _write(store, 1, author=CAROL, topics=["deploys"], scope=PLATFORM_SCOPE)
    assert order(OwnersFile.empty()) == ["p3"]

    # The fallback follows the listed experts, once.
    assert order(OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p1"])])) == [
        "p1",
        "p3",
    ]
    assert order(OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p3"])])) == ["p3"]

    # A person scope is its person's; a scope no one reads has no expert at all.
    assert order(listed, "person:p1") == ["p1"]
    assert order(listed, "team:ghost") == []
