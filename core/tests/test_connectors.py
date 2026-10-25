from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hivewise_core.connectors import Document, FetchResult, document_key

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
LINK = "file:///home/alice/.claude/projects/p/memory/deploys.md"


def doc(**overrides: object) -> Document:
    base: dict[str, object] = dict(
        connector="memory", link=LINK, kind="memory", text="Deploys on Tuesday.", captured_at=T0
    )
    base.update(overrides)
    return Document.model_validate(base)


def test_document_key_is_stable_and_short() -> None:
    assert document_key(LINK) == "004a31315a"
    assert document_key(LINK) == document_key(LINK)
    assert document_key(LINK + "x") != document_key(LINK)
    assert len(document_key("")) == 10


def test_document_is_frozen_and_forbids_extra() -> None:
    d = doc()
    assert d.participants == [] and d.metadata == {}
    assert d.started_at is None and d.project is None and d.scope_hint is None
    with pytest.raises(ValidationError):
        d.text = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        doc(unexpected="x")
    with pytest.raises(ValidationError):
        doc(kind="email")
    with pytest.raises(ValidationError):
        doc(captured_at=datetime(2026, 10, 1, 9, 0))  # a naive time is refused


def test_fetch_result_defaults_waiting_to_zero() -> None:
    result = FetchResult(documents=[doc()], next_cursor=None)
    assert result.waiting == 0
    with pytest.raises(ValidationError):
        FetchResult(documents=[], next_cursor=None, waiting=-1)
