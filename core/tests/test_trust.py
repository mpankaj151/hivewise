"""Trust: the score an item starts at, from the authority of its first source's type."""

import pytest

from hivewise_core.schema import Source
from hivewise_core.testing.factories import T0, make_item
from hivewise_core.trust import DEFAULT_SOURCE_AUTHORITY, base_trust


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
