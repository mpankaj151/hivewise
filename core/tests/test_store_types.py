from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hivewise_core.store import SearchQuery


def test_search_query_requires_aware_as_of() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        SearchQuery(as_of="2026-01-01")
    with pytest.raises(ValidationError, match="timezone"):
        SearchQuery(as_of=datetime(2026, 1, 1))
    aware = datetime(2026, 1, 1, tzinfo=UTC)
    assert SearchQuery(as_of=aware).as_of == aware
    assert SearchQuery(as_of="2026-01-01T00:00:00Z").as_of == aware
