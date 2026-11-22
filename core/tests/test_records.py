import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import named_scopes
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.records import (
    AuditEvent,
    Dispute,
    Identities,
    KBMeta,
    KeyRecord,
    MessageKind,
    MessageState,
    NeedsReviewChunk,
    Notice,
    NoticeKind,
    OutboxMessage,
    Person,
    Principal,
    SourceState,
    TokenRecord,
    Vote,
    author_keys,
    bot_scopes_valid,
    forget_keys,
    keyed_hash,
)
from hivewise_core.schema import EXCERPT_MAX, Author, new_item_id
from hivewise_core.testing.factories import (
    ALICE_HUMAN,
    ALICE_PERSON,
    BOB_HUMAN,
    BOB_PERSON,
    T0,
    agent_for,
    make_dispute,
    make_key,
    make_token,
)


def test_author_keys_linked_and_unlinked() -> None:
    linked = Author(person_id="p1", display_name="Alice  Smith", harvester_id="h1")
    unlinked = Author(person_id=None, display_name="Alice Smith.", harvester_id="h2")
    assert author_keys(linked) == ["person:p1", "name:alice smith"]
    assert author_keys(unlinked) == ["name:alice smith"]


def test_forget_keys_are_the_author_keys_plus_the_author_free_key_for_everyone() -> None:
    linked = Author(person_id="p1", display_name="Alice  Smith", harvester_id="h1")
    unlinked = Author(person_id=None, display_name="Alice Smith.", harvester_id="h2")
    assert forget_keys(linked, everyone=False) == ["person:p1", "name:alice smith"]
    assert forget_keys(linked, everyone=True) == ["person:p1", "name:alice smith", None]
    assert forget_keys(unlinked, everyone=True) == ["name:alice smith", None]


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


def test_identities_default_to_unlinked_and_forbid_extras() -> None:
    blank = Identities()
    assert (blank.oidc_subject, blank.slack_user_id, blank.git_email, blank.speaker_names) == (
        None,
        None,
        None,
        [],
    )
    linked = Identities(
        oidc_subject="sub-1", slack_user_id="U1", git_email="a@example.com", speaker_names=["Al"]
    )
    assert Identities.model_validate_json(linked.model_dump_json()) == linked
    with pytest.raises(ValidationError):
        Identities.model_validate({"email": "a@example.com"})
    with pytest.raises(ValidationError):
        linked.git_email = "b@example.com"  # type: ignore[misc]


def test_a_linked_time_needs_a_slack_id() -> None:
    with pytest.raises(StoreError):
        Identities.build(slack_linked_at=T0)
    linked = Identities.build(slack_user_id="U1", slack_linked_at=T0)
    assert (linked.slack_user_id, linked.slack_linked_at) == ("U1", T0)
    blank = Identities()
    assert (blank.slack_linked_at, blank.notify_email) == (None, None)


def test_person_needs_an_id_and_a_name_and_defaults_to_a_non_admin() -> None:
    alice = Person(person_id="p1", display_name="Alice", teams=["platform"], org="acme")
    bob = Person(person_id="p2", display_name="Bob", teams=["finance"], org="acme")
    assert (alice, bob) == (ALICE_PERSON, BOB_PERSON)
    assert not ALICE_PERSON.admin and not BOB_PERSON.admin
    bare = Person(person_id="p3", display_name="Carol")
    assert (bare.identities, bare.teams, bare.org, bare.admin) == (Identities(), [], None, False)
    assert Person.model_validate_json(ALICE_PERSON.model_dump_json()) == ALICE_PERSON
    for bad in (
        {"person_id": "", "display_name": "Carol"},
        {"person_id": "p3", "display_name": ""},
    ):
        with pytest.raises(ValidationError):
            Person.model_validate(bad)
    with pytest.raises(ValidationError):
        Person.model_validate({"person_id": "p3", "display_name": "Carol", "role": "admin"})
    with pytest.raises(ValidationError):
        ALICE_PERSON.admin = True  # type: ignore[misc]


def test_key_record_times_are_aware_and_make_key_derives_the_id() -> None:
    key = make_key("p1")
    zero_key = base64.urlsafe_b64decode("A" * 43 + "=")
    assert zero_key == bytes(32)
    assert key == KeyRecord(
        key_id=hashlib.sha256(zero_key).hexdigest()[:16],
        person_id="p1",
        device_label="test",
        public_key="A" * 43,
        enrolled_at=T0,
    )
    assert (key.revoked_at, key.compromised_since, key.reason) == (None, None, None)
    assert KeyRecord.model_validate_json(key.model_dump_json()) == key
    # The id follows an overridden public key, and an explicit id wins.
    other = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    assert (
        make_key("p1", public_key=other).key_id == hashlib.sha256(bytes(range(32))).hexdigest()[:16]
    )
    assert make_key("p1", public_key=other, key_id="k-explicit").key_id == "k-explicit"
    with pytest.raises(ValidationError, match="timezone"):
        make_key("p1", enrolled_at=datetime(2026, 1, 1))
    with pytest.raises(ValidationError, match="timezone"):
        make_key("p1", revoked_at=datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        KeyRecord.model_validate({**key.model_dump(), "secret": "x"})


def test_dispute_needs_a_ulid_and_at_least_one_item() -> None:
    a, b = new_item_id(), new_item_id()
    dispute = make_dispute([a, b], scope="team:platform", owner="p1", opened_at=T0)
    assert dispute.item_ids == [a, b] and len(dispute.id) == 26
    assert (dispute.closed_at, dispute.ruling_id) == (None, None)
    assert Dispute.model_validate_json(dispute.model_dump_json()) == dispute
    fields = dispute.model_dump()
    for bad in ({"item_ids": []}, {"id": "short"}, {"opened_at": datetime(2026, 1, 1)}):
        with pytest.raises(ValidationError):
            Dispute.model_validate({**fields, **bad})
    # owner has no default: a dispute always says whether it has one.
    with pytest.raises(ValidationError):
        Dispute.model_validate({k: v for k, v in fields.items() if k != "owner"})
    with pytest.raises(ValidationError):
        Dispute.model_validate({**fields, "members": [a]})
    # replace revalidates, and its StoreError names only the type, never an input value.
    assert dispute.replace(owner=None) == dispute.model_copy(update={"owner": None})
    with pytest.raises(StoreError) as refused:
        dispute.replace(item_ids=[], scope="team:secret-scope")
    assert str(refused.value) == "invalid Dispute: ValidationError"


def test_token_record_binds_a_person_or_team_and_org_scopes_never_both() -> None:
    person = make_token()
    assert (person.kind, person.person_id, person.scopes, person.owner) == (
        "person",
        "p1",
        [],
        "p1",
    )
    assert (len(person.token_id), person.label, person.issued_at, person.revoked_at) == (
        26,
        "test",
        T0,
        None,
    )
    assert TokenRecord.model_validate_json(person.model_dump_json()) == person
    # The stored hash stays out of the record's repr, so a logged record never carries it.
    assert person.secret_hash == "0" * 64 and "0" * 64 not in repr(person)
    bot = make_token("bot", None)
    assert (bot.kind, bot.person_id, bot.scopes, bot.owner) == (
        "bot",
        None,
        ["team:platform"],
        "p1",
    )
    assert make_token("bot", None, scopes=["team:platform", "org:acme"]).scopes == [
        "team:platform",
        "org:acme",
    ]

    # A bot bound to a person as well is refused; build names only the type.
    bot_fields = bot.model_dump()
    with pytest.raises(StoreError) as refused:
        TokenRecord.build(**{**bot_fields, "person_id": "p1"})
    assert str(refused.value) == "invalid TokenRecord: ValidationError"
    with pytest.raises(ValidationError):
        make_token("bot", "p1")
    # A bot reads team and org scopes only: never a person scope, `*` or any non-scope.
    for scopes in (
        ["person:p1"],
        ["team:platform", "person:p1"],
        ["*"],
        ["platform"],
        ["team:"],
        [],
    ):
        assert not bot_scopes_valid(scopes)
        with pytest.raises(ValidationError):
            TokenRecord.model_validate({**bot_fields, "scopes": scopes})
    assert bot_scopes_valid(["team:platform"]) and bot_scopes_valid(["org:acme", "team:finance"])

    # A person token is owned by its person and carries no scopes.
    person_fields = person.model_dump()
    for bad in (
        {"owner": "p2"},
        {"person_id": None},
        {"scopes": ["team:platform"]},
        {"secret_hash": "0" * 63},
        {"secret_hash": "0" * 65},
        {"secret_hash": "g" * 64},
        {"token_id": "short"},
        # 26 characters, but not the Crockford shape new_item_id emits.
        {"token_id": "01arz3ndektsv4rrffq69g5fav"},
        {"token_id": "01NOSUCHTOKEN00000000000AA"},
        {"kind": "agent"},
        {"owner": "", "person_id": ""},
        {"label": ""},
        {"issued_at": datetime(2026, 1, 1)},
        {"revoked_at": datetime(2026, 1, 1)},
        {"secret": "x"},
    ):
        with pytest.raises(ValidationError):
            TokenRecord.model_validate({**person_fields, **bad})


def test_principal_is_a_human_or_an_agent() -> None:
    alice = Principal(id="p1", person_id="p1", kind="human")
    bob = Principal(id="p2", person_id="p2", kind="human")
    assert (alice, bob) == (ALICE_HUMAN, BOB_HUMAN)
    assert agent_for("p1") == Principal(id="agent:p1", person_id="p1", kind="agent")
    assert Principal.model_validate_json(agent_for("p2").model_dump_json()) == agent_for("p2")
    with pytest.raises(ValidationError):
        Principal.model_validate({"id": "bot", "person_id": None, "kind": "bot"})
    with pytest.raises(ValidationError):
        Principal.model_validate({"id": "p1", "kind": "human"})


def test_vote_is_helpful_or_wrong_at_an_aware_time() -> None:
    vote = Vote(item_id=new_item_id(), principal=ALICE_HUMAN, value="wrong", note="stale", time=T0)
    assert vote.flags == []
    assert Vote.model_validate_json(vote.model_dump_json()) == vote
    fields = vote.model_dump()
    for bad in ({"value": "maybe"}, {"time": datetime(2026, 1, 1)}, {"weight": 2}):
        with pytest.raises(ValidationError):
            Vote.model_validate({**fields, **bad})
    # build validates the way replace does: a StoreError naming only the type.
    assert Vote.build(**fields) == vote
    with pytest.raises(StoreError) as refused:
        Vote.build(**{**fields, "value": "maybe"})
    assert str(refused.value) == "invalid Vote: ValidationError"


def test_notice_kind_is_an_enum_and_the_excerpt_is_capped() -> None:
    assert [k.value for k in NoticeKind] == [
        "wider_conflict",
        "co_contributor",
        "held",
        "contested",
        "question_assigned",
        "answer_proposed",
        "question_answered",
    ]
    notice = Notice(
        id=new_item_id(),
        recipient="p2",
        kind=NoticeKind.CO_CONTRIBUTOR,
        item_id=None,
        source_link="slack://m/9",
        excerpt="x" * EXCERPT_MAX,
        captured_at=T0,
        created_at=T0 + timedelta(hours=1),
    )
    assert notice.dismissed_at is None
    assert Notice.model_validate_json(notice.model_dump_json()) == notice
    fields = notice.model_dump()
    assert Notice.model_validate({**fields, "kind": "held"}).kind is NoticeKind.HELD
    for bad in (
        {"excerpt": "x" * (EXCERPT_MAX + 1)},
        {"kind": "flagged"},
        {"id": "short"},
        {"created_at": datetime(2026, 1, 1)},
        {"claim": "Deploys happen on Tuesday."},
    ):
        with pytest.raises(ValidationError):
            Notice.model_validate({**fields, **bad})


def test_an_outbox_message_holds_ids_and_times_only() -> None:
    # No text field: a message's text is rendered from the store when it is sent.
    assert set(OutboxMessage.model_fields) == {
        "id",
        "kind",
        "recipients",
        "notice_id",
        "item_id",
        "dispute_id",
        "source",
        "event",
        "state",
        "created_at",
        "not_before",
        "attempts",
        "sent_at",
        "transport_ref",
        "conversation",
        "included",
        "error",
        "named_scopes",  # a scope is an identifier, not text
    }
    notice = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.NOTICE,
        recipients=["p1"],
        notice_id=new_item_id(),
        created_at=T0,
        not_before=T0,
    )
    assert notice.state is MessageState.PENDING
    assert notice.attempts == 0 and notice.included == []
    thread = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.DISPUTE_THREAD,
        recipients=["p1", "p3"],
        dispute_id=new_item_id(),
        event="opened",
        created_at=T0,
        not_before=T0,
    )
    assert thread.recipients == ["p1", "p3"]
    queue = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.REVIEW_QUEUE,
        recipients=["p1"],
        source="standup",
        created_at=T0,
        not_before=T0,
    )
    assert queue.source == "standup"

    base = notice.model_dump()
    for bad in (
        {"notice_id": None},  # a NOTICE with no notice_id
        {"recipients": ["p1", "p3"]},  # a NOTICE with two recipients
        {"kind": MessageKind.DISPUTE_THREAD, "dispute_id": new_item_id()},  # no event
        {"kind": MessageKind.REVIEW_QUEUE},  # no source
        {"recipients": []},
        {**thread.model_dump(), "recipients": []},
        {**queue.model_dump(), "recipients": []},
    ):
        with pytest.raises(StoreError) as refused:
            OutboxMessage.build(**{**base, **bad})
        assert str(refused.value) == "invalid OutboxMessage: ValidationError"


def test_an_app_reply_names_its_item_ref_and_one_recipient() -> None:
    reply = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.APP_REPLY,
        recipients=["p1"],
        item_id=new_item_id(),
        included=[new_item_id()],
        state=MessageState.RECALL,
        created_at=T0,
        not_before=T0,
        transport_ref="slack:C0PLATFORM:1700000000.000100",
    )
    assert reply.kind == "app_reply"
    for state in (MessageState.DELETED, MessageState.UNDELETABLE):
        assert reply.replace(state=state).state is state
    base = reply.model_dump()
    for bad in (
        {"item_id": None},
        {"transport_ref": None},
        {"recipients": ["p1", "p3"]},
        {"state": MessageState.PENDING},
        {"state": MessageState.SENT},
    ):
        with pytest.raises(StoreError) as refused:
            OutboxMessage.build(**{**base, **bad})
        assert str(refused.value) == "invalid OutboxMessage: ValidationError"


def test_a_stored_message_without_named_scopes_reads_as_none() -> None:
    notice = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.NOTICE,
        recipients=["p1"],
        notice_id=new_item_id(),
        created_at=T0,
        not_before=T0,
        named_scopes=["team:platform"],
    )
    stored = json.loads(notice.model_dump_json())
    del stored["named_scopes"]
    assert OutboxMessage.model_validate_json(json.dumps(stored)).named_scopes is None


def test_the_message_kinds_are_pinned() -> None:
    """A new kind breaks this test, so whoever adds one names it in `named_scopes` (ruling
    R4-1) and in every reader of `kind`."""
    assert {kind.value for kind in MessageKind} == {
        "notice",
        "dispute_thread",
        "review_queue",
        "app_reply",
    }


def test_named_scopes_fails_closed_for_a_kind_it_does_not_name() -> None:
    store = MemoryStore(FakeEmbedder(16))
    notice = OutboxMessage.build(
        id=new_item_id(),
        kind=MessageKind.NOTICE,
        recipients=["p1"],
        notice_id=new_item_id(),
        created_at=T0,
        not_before=T0,
    )
    assert named_scopes(store, notice, known={}) == []
    # A kind added later, not yet named there, shows its ref to no one.
    later = notice.model_copy(update={"kind": "export_notice"})
    assert named_scopes(store, later, known={}) is None


def test_a_source_state_round_trips() -> None:
    state = SourceState.build(name="standup", scope="team:platform", owner="p1", digest="d" * 64)
    assert state.opted_in_at is None and state.failures == 0 and state.spend == {}
    assert SourceState.model_validate(state.model_dump(mode="json")) == state
    with pytest.raises(StoreError):
        state.replace(failures=-1)
    ran = state.replace(
        opted_in_at=T0, next_run=T0 + timedelta(hours=1), spend={"extract": 120, "screen": 40}
    )
    assert SourceState.model_validate(ran.model_dump(mode="json")) == ran

    chunk = NeedsReviewChunk.build(
        id=new_item_id(),
        source="standup",
        scope="team:platform",
        link="meeting://standup/1",
        chunk_index=0,
        text='{"speaker": "S1", "text": "Rollbacks need two approvals."}',
        error="ValidationError",
        created_at=T0,
    )
    assert "Rollbacks" not in repr(chunk)
    assert NeedsReviewChunk.model_validate(chunk.model_dump(mode="json")) == chunk
    assert set(NeedsReviewChunk.model_fields) == {
        "id",
        "source",
        "scope",
        "link",
        "chunk_index",
        "text",
        "error",
        "flagged",
        "created_at",
    }
