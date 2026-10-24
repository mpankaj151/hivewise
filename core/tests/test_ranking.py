from datetime import UTC, datetime, timedelta

import pytest

from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion


def test_rrf_prefers_items_high_in_both_lists() -> None:
    scores = reciprocal_rank_fusion([["a", "b", "c"], ["b", "a", "d"]])
    assert scores["a"] == pytest.approx(1 / 61 + 1 / 62)
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["c"] == pytest.approx(1 / 63)
    assert scores["d"] == pytest.approx(1 / 63)
    assert set(scores) == {"a", "b", "c", "d"}


def test_rrf_with_one_empty_list_still_ranks_the_other() -> None:
    assert reciprocal_rank_fusion([[], ["x"]]) == {"x": pytest.approx(1 / 61)}


def test_boost_rewards_trust_and_recency() -> None:
    now = datetime(2026, 10, 10, tzinfo=UTC)
    base = 1.0
    assert boost(base, trust=1.0, ingested_at=now, now=now) == pytest.approx(1.1)
    assert boost(base, trust=0.0, ingested_at=now - timedelta(days=31), now=now) == pytest.approx(
        0.5
    )
    assert boost(base, trust=0.5, ingested_at=None, now=now) == pytest.approx(0.75)


def test_cosine() -> None:
    assert cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert cosine([0, 0], [1, 0]) == 0.0
