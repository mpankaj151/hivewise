"""Trust: the score an item starts at, from the authority of its first source's type, and the
score it has, recomputed from that, its corroborators and its votes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from hivewise_core.records import Vote
from hivewise_core.schema import Item

# The trust an item starts at, by its first source's type (`[ingest.source_authority]`).
DEFAULT_SOURCE_AUTHORITY: dict[str, float] = {
    "session": 0.5,
    "memory": 0.5,
    "manual": 0.6,
    "meeting": 0.7,
    "slack": 0.4,
    "ruling": 0.9,
}
_UNKNOWN_SOURCE = 0.5  # the authority of a source type `authority` does not name


_CORROBORATION_STEP = 0.1  # per distinct corroborating person
_CORROBORATION_MAX = 0.3
# What one vote adds, by its principal's kind and its value.
_VOTE_WEIGHT: dict[tuple[str, str], float] = {
    ("human", "helpful"): 0.1,
    ("human", "wrong"): -0.15,
    ("agent", "helpful"): 0.03,
    ("agent", "wrong"): -0.05,
}


def base_trust(item: Item, authority: Mapping[str, float]) -> float:
    """The authority of the item's first source's type; 0.5 for a type it does not name."""
    return authority.get(item.core.sources[0].type, _UNKNOWN_SOURCE)


def compute_trust(item: Item, votes: Sequence[Vote], *, authority: Mapping[str, float]) -> float:
    """The item's trust: its base trust, plus 0.1 per distinct corroborating person up to
    0.3, plus each vote's weight, clamped to [0, 1] and rounded to 3 places.

    A human's helpful vote adds 0.1 and wrong takes 0.15; an agent's adds 0.03 and takes 0.05.
    It is recomputed from the record every time, never incremented: the stored trust plays
    no part.
    """
    corroborators = len({entry.person_id for entry in item.corroborated_by})
    total = (
        base_trust(item, authority)
        + min(_CORROBORATION_MAX, _CORROBORATION_STEP * corroborators)
        + sum(_VOTE_WEIGHT[(vote.principal.kind, vote.value)] for vote in votes)
    )
    return round(min(1.0, max(0.0, total)), 3)
