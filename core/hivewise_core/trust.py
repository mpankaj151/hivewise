"""Trust: the score an item starts at, from the authority of its first source's type."""

from __future__ import annotations

from collections.abc import Mapping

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


def base_trust(item: Item, authority: Mapping[str, float]) -> float:
    """The authority of the item's first source's type; 0.5 for a type it does not name."""
    return authority.get(item.core.sources[0].type, _UNKNOWN_SOURCE)
