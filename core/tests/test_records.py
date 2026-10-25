from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hivewise_core.records import AuditEvent, KBMeta, author_keys, keyed_hash
from hivewise_core.schema import Author


def test_author_keys_linked_and_unlinked() -> None:
    linked = Author(person_id="p1", display_name="Alice  Smith", harvester_id="h1")
    unlinked = Author(person_id=None, display_name="Alice Smith.", harvester_id="h2")
    assert author_keys(linked) == ["person:p1", "name:alice smith"]
    assert author_keys(unlinked) == ["name:alice smith"]


def test_keyed_hash_is_secret_and_author_dependent() -> None:
    h = "ab" * 32
    a = keyed_hash("s1", h, "person:p1")
    assert a == keyed_hash("s1", h, "person:p1")
    assert a != keyed_hash("s2", h, "person:p1")
    assert a != keyed_hash("s1", h, "person:p2")
    assert a != keyed_hash("s1", h, None)
    assert len(a) == 64


def test_audit_event_has_no_claim_field() -> None:
    assert "claim" not in AuditEvent.model_fields and "content_hash" not in AuditEvent.model_fields
    plain = AuditEvent(
        time=datetime(2026, 1, 1, tzinfo=UTC),
        actor="p1",
        on_behalf_of=None,
        action="insert",
        item_id="x",
    )
    related = AuditEvent(
        time=datetime(2026, 1, 1, tzinfo=UTC),
        actor="p1",
        on_behalf_of=None,
        action="link:supersedes",
        item_id="x",
        related_id="x",
    )
    assert plain.related_id is None and related.related_id == "x"


def test_audit_event_rejects_naive_time() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        AuditEvent(
            time=datetime(2026, 1, 1),
            actor="p1",
            on_behalf_of=None,
            action="insert",
            item_id="x",
        )


def test_kbmeta_secret_is_hidden_from_repr_and_str() -> None:
    meta = KBMeta(embedding_model="m", embedding_dimension=4, schema_version=1, secret="s3cret")
    assert "s3cret" not in repr(meta) and "s3cret" not in str(meta)
    assert meta.secret == "s3cret"
