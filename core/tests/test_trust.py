"""Trust: the score an item starts at, from the authority of its first source's type, and the
score recomputed from its corroborators and votes."""

from typing import Literal

import pytest

from hivewise_core.records import Principal, Vote
from hivewise_core.schema import Corroboration, Item, Source, new_item_id
from hivewise_core.testing.factories import ALICE_HUMAN, T0, agent_for, make_item
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY, base_trust, compute_trust


def _from(source_type: str) -> Source:
    return Source(type=source_type, link="session://1", excerpt="deploys", captured_at=T0)


def test_the_default_source_authorities_are_the_spec_values() -> None:
    assert DEFAULT_SOURCE_AUTHORITY == {
        "session": 0.5,
        "memory": 0.5,
        "manual": 0.6,
        "meeting": 0.7,
        "slack": 0.4,
        "ruling": 0.9,
    }


@pytest.mark.parametrize(("source_type", "trust"), sorted(DEFAULT_SOURCE_AUTHORITY.items()))
def test_base_trust_is_the_authority_of_the_first_sources_type(
    source_type: str, trust: float
) -> None:
    item = make_item(sources=[_from(source_type)])
    assert base_trust(item, DEFAULT_SOURCE_AUTHORITY) == trust


def test_a_source_type_with_no_authority_starts_at_one_half() -> None:
    item = make_item(sources=[_from("carrier-pigeon")])
    assert base_trust(item, DEFAULT_SOURCE_AUTHORITY) == 0.5
    assert base_trust(item, {}) == 0.5


def test_only_the_first_source_counts() -> None:
    first = Source(type="slack", link="slack://1", excerpt="deploys", captured_at=T0)
    second = Source(type="ruling", link="ruling://1", excerpt="deploys", captured_at=T0)
    item = make_item(sources=[first, second])
    assert base_trust(item, DEFAULT_SOURCE_AUTHORITY) == 0.4


def test_base_trust_reads_the_authority_it_is_given() -> None:
    item = make_item(sources=[_from("manual")])
    assert base_trust(item, {**DEFAULT_SOURCE_AUTHORITY, "manual": 0.8}) == 0.8


# --- compute_trust ---------------------------------------------------------------------------


def _corroborated(item: Item, *person_ids: str) -> Item:
    entries = [
        Corroboration(entry_id=new_item_id(), person_id=pid, signer_key_id=None, ingested_at=T0)
        for pid in person_ids
    ]
    return item.model_copy(update={"corroborated_by": entries})


def _vote(principal: Principal, value: Literal["helpful", "wrong"]) -> Vote:
    return Vote(item_id=new_item_id(), principal=principal, value=value, note=None, time=T0)


HUMAN_WRONG = _vote(ALICE_HUMAN, "wrong")


def test_compute_trust_is_bounded_and_recomputed_from_the_record() -> None:
    manual_item = make_item(sources=[_from("manual")])
    two_corroborators = _corroborated(make_item(), "p2", "p3")
    item = make_item()
    assert compute_trust(manual_item, [], authority=DEFAULT_SOURCE_AUTHORITY) == 0.6
    assert (
        compute_trust(two_corroborators, [HUMAN_WRONG], authority=DEFAULT_SOURCE_AUTHORITY) == 0.55
    )
    assert compute_trust(item, [HUMAN_WRONG] * 10, authority=DEFAULT_SOURCE_AUTHORITY) == 0.0
    # The upper bound too: a ruling's 0.9, three corroborators and two helpful humans.
    ruled = _corroborated(make_item(sources=[_from("ruling")]), "p2", "p3", "p4")
    helpful = [_vote(ALICE_HUMAN, "helpful")] * 2
    assert compute_trust(ruled, helpful, authority=DEFAULT_SOURCE_AUTHORITY) == 1.0
    # Recomputed, never incremented: the stored trust plays no part.
    stored = manual_item.model_copy(update={"trust": 0.95})
    assert compute_trust(stored, [], authority=DEFAULT_SOURCE_AUTHORITY) == 0.6
    # The authority it is given, as kb.toml sets it.
    assert compute_trust(manual_item, [], authority={"manual": 0.8}) == 0.8


@pytest.mark.parametrize(
    ("principal", "value", "trust"),
    [
        (ALICE_HUMAN, "helpful", 0.6),
        (ALICE_HUMAN, "wrong", 0.35),
        (agent_for("p1"), "helpful", 0.53),
        (agent_for("p1"), "wrong", 0.45),
    ],
    ids=["human-helpful", "human-wrong", "agent-helpful", "agent-wrong"],
)
def test_each_vote_moves_trust_by_its_principals_kind_and_value(
    principal: Principal, value: Literal["helpful", "wrong"], trust: float
) -> None:
    votes = [_vote(principal, value)]
    assert compute_trust(make_item(), votes, authority=DEFAULT_SOURCE_AUTHORITY) == trust


def test_corroborators_count_once_per_person_and_at_most_three() -> None:
    def trust(*person_ids: str) -> float:
        item = _corroborated(make_item(), *person_ids)
        return compute_trust(item, [], authority=DEFAULT_SOURCE_AUTHORITY)

    assert trust() == 0.5
    assert trust("p2", "p2") == 0.6  # one person corroborating twice counts once
    assert trust("p2", "p3", "p4") == 0.8
    assert trust("p2", "p3", "p4", "p5", "p6") == 0.8  # capped at +0.3
