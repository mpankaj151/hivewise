from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hivewise_core.matching import AUTO_CLOSER
from hivewise_core.schema import Corroboration, Item, MergedSource, Source
from hivewise_core.store import RESERVED_PERSON_IDS, SearchQuery, StoreSnapshot, merged_in_order
from hivewise_core.testing.factories import ALICE, T0, make_item


def test_the_auto_closer_is_a_reserved_person_id() -> None:
    assert AUTO_CLOSER in RESERVED_PERSON_IDS


def _with_entries(item: Item, merged: list[str], corroborations: list[str]) -> Item:
    source = Source(type="session", link="session://m", excerpt="merged", captured_at=T0)
    return item.model_copy(
        update={
            "merged_sources": [
                MergedSource(
                    entry_id=entry_id,
                    item_id=f"merged-{entry_id}",
                    author=ALICE,
                    content_hash="0" * 64,
                    signer_key_id=None,
                    ingested_at=T0,
                    source=source,
                )
                for entry_id in merged
            ],
            "corroborated_by": [
                Corroboration(entry_id=entry_id, person_id="p1", signer_key_id=None, ingested_at=T0)
                for entry_id in corroborations
            ],
        }
    )


def test_merged_in_order_follows_each_order_then_target_and_position() -> None:
    first, second = sorted([make_item(), make_item()], key=lambda item: item.core.id)
    a = _with_entries(first, ["m2", "m1"], ["c1"])
    b = _with_entries(second, ["m4", "m3"], ["c2", "c3"])
    empty = {name: [] for name in StoreSnapshot.model_fields}
    snapshot = StoreSnapshot.model_validate(
        {
            **empty,
            "items": [b, a],
            "merged_order": ["m3", "m1"],
            "corroboration_order": ["c3"],
        }
    )
    merged, corroborations = merged_in_order(snapshot)
    # The entries each order names, in its order; then the rest by target id and position.
    assert [(target, entry.entry_id) for target, entry in merged] == [
        (b.core.id, "m3"),
        (a.core.id, "m1"),
        (a.core.id, "m2"),
        (b.core.id, "m4"),
    ]
    assert [(target, entry.entry_id) for target, entry in corroborations] == [
        (b.core.id, "c3"),
        (a.core.id, "c1"),
        (b.core.id, "c2"),
    ]


def test_search_query_requires_aware_as_of() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        SearchQuery(as_of="2026-01-01")
    with pytest.raises(ValidationError, match="timezone"):
        SearchQuery(as_of=datetime(2026, 1, 1))
    aware = datetime(2026, 1, 1, tzinfo=UTC)
    assert SearchQuery(as_of=aware).as_of == aware
    assert SearchQuery(as_of="2026-01-01T00:00:00Z").as_of == aware
