"""Fusion and boosting shared by every adapter, so ranking is adapter-independent."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta


def reciprocal_rank_fusion(rankings: Sequence[Sequence[str]], k: int = 60) -> dict[str, float]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for position, item_id in enumerate(ranking, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + position)
    return scores


def boost(
    score: float,
    *,
    trust: float,
    ingested_at: datetime | None,
    now: datetime,
    recency_days: int = 30,
) -> float:
    recent = ingested_at is not None and now - ingested_at <= timedelta(days=recency_days)
    return score * (0.5 + 0.5 * trust) * (1.1 if recent else 1.0)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
