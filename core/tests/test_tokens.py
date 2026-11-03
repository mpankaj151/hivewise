"""The shared adapter rules for tokens and insert, and core's own on-behalf-of audit rows."""

from datetime import timedelta

import pytest

from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import audit
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Approval, Status
from hivewise_core.store import InsertOutcome, insert_outcome, revoked_token, upserted_token
from hivewise_core.testing.factories import T0, make_item, make_token


def test_upserted_token_keeps_revocation_and_refuses_rebinding() -> None:
    token = make_token()
    assert upserted_token(None, token) == token
    # A stored token takes the incoming label; an unrevoked one takes an incoming revocation.
    relabelled = token.replace(label="laptop agent")
    assert upserted_token(token, relabelled) == relabelled
    revoking = token.replace(revoked_at=T0 + timedelta(hours=1))
    assert upserted_token(token, revoking) == revoking
    # A stored revocation stands, whether the incoming copy clears or moves it.
    revoked = token.replace(revoked_at=T0)
    assert upserted_token(revoked, relabelled) == relabelled.replace(revoked_at=T0)
    assert upserted_token(revoked, revoking) == revoked
    # A bot may be handed to a new owner and keep its binding.
    bot = make_token("bot", None, owner="p1")
    handed = bot.replace(owner="p2", label="ci bot")
    assert upserted_token(bot, handed) == handed

    # The binding never changes: kind, person and scopes. The refusals name no value.
    same_id = {"token_id": token.token_id}
    for stored, incoming in (
        (token, make_token("bot", None, **same_id)),
        (token, make_token(person_id="p2", **same_id)),
        (bot, bot.replace(scopes=["team:finance"])),
        (bot, bot.replace(scopes=["team:platform", "org:acme"])),
    ):
        with pytest.raises(StoreError, match=r"^put_token cannot rebind a token$"):
            upserted_token(stored, incoming)
    # Nor does the secret behind the id, revoked or not.
    for stored in (token, revoked):
        with pytest.raises(StoreError, match=r"^put_token cannot change a token's secret$"):
            upserted_token(stored, stored.replace(secret_hash="1" * 64))


def test_revoked_token_keeps_the_first_revoked_at() -> None:
    token = make_token()
    first = revoked_token(token, revoked_at=T0)
    assert first == token.replace(revoked_at=T0)
    assert revoked_token(first, revoked_at=T0 + timedelta(days=1)) == first


def test_insert_outcome_matches_the_sqlite_rule() -> None:
    active = make_item()
    assert insert_outcome(None, active) == (InsertOutcome.CREATED, None)
    assert insert_outcome(active, active) == (InsertOutcome.NOOP, None)
    changed = active.model_copy(
        update={"core": active.core.model_copy(update={"topics": ["releases"]})}
    )
    assert insert_outcome(active, changed) == (InsertOutcome.REJECTED, "id_conflict")
    # A resend of a stored row that is not a candidate, whatever its status, changes nothing.
    superseded = active.model_copy(update={"status": Status.SUPERSEDED})
    assert insert_outcome(superseded, active) == (InsertOutcome.NOOP, None)

    unapproved = make_item(Status.CANDIDATE)
    incoming = unapproved.model_copy(update={"status": Status.ACTIVE})
    assert insert_outcome(unapproved, incoming) == (InsertOutcome.REJECTED, "unapproved_candidate")
    # The signed core is compared first: a changed core is a conflict even on a candidate.
    edited = incoming.model_copy(
        update={"core": incoming.core.model_copy(update={"claim": "Deploys happen daily."})}
    )
    assert insert_outcome(unapproved, edited) == (InsertOutcome.REJECTED, "id_conflict")

    approved = make_item(Status.CANDIDATE, approval=Approval(approver="p1", approved_at=T0))
    promoted = approved.model_copy(update={"status": Status.ACTIVE})
    assert insert_outcome(approved, promoted) == (InsertOutcome.PROMOTED, None)

    # An item an earlier item of the same insert call staged decides first, whatever is
    # stored: the same core again is a NOOP, another core an id_conflict.
    assert insert_outcome(None, active, earlier=active) == (InsertOutcome.NOOP, None)
    assert insert_outcome(approved, promoted, earlier=promoted) == (InsertOutcome.NOOP, None)
    assert insert_outcome(None, changed, earlier=active) == (InsertOutcome.REJECTED, "id_conflict")
    assert insert_outcome(active, active, earlier=changed) == (
        InsertOutcome.REJECTED,
        "id_conflict",
    )


def test_core_audit_names_on_behalf_of_or_takes_the_acting_blocks() -> None:
    store = MemoryStore(FakeEmbedder(dimension=8))
    audit(store, action="x", item_id=None, actor="t", now=T0, on_behalf_of="p8")
    with store.acting_for("p9"):
        audit(store, action="y", item_id=None, actor="t", now=T0)
        audit(store, action="z", item_id=None, actor="t", now=T0, on_behalf_of="p8")
    audit(store, action="w", item_id=None, actor="t", now=T0)
    assert [(e.action, e.on_behalf_of) for e in store.query_audit()] == [
        ("x", "p8"),
        ("y", "p9"),
        ("z", "p8"),
        ("w", None),
    ]
