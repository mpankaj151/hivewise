"""Factories and fixtures shared by the contract suite and package tests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from hivewise_core.keys import key_id_for
from hivewise_core.records import Dispute, KeyRecord, Person, Principal, TokenRecord
from hivewise_core.schema import (
    SCHEMA_VERSION,
    Approval,
    Author,
    Item,
    Kind,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)

PLATFORM = Reader(person_id="p1", scopes=frozenset({"person:p1", "team:platform", "org:acme"}))
FINANCE = Reader(person_id="p2", scopes=frozenset({"person:p2", "team:finance", "org:acme"}))
SOLO = Reader(person_id="solo", scopes=None)

ALICE = Author(person_id="p1", display_name="Alice", harvester_id="h1")
BOB = Author(person_id="p2", display_name="Bob", harvester_id="h2")

ALICE_PERSON = Person(person_id="p1", display_name="Alice", teams=["platform"], org="acme")
BOB_PERSON = Person(person_id="p2", display_name="Bob", teams=["finance"], org="acme")

ALICE_HUMAN = Principal(id="p1", person_id="p1", kind="human")
BOB_HUMAN = Principal(id="p2", person_id="p2", kind="human")

# The team the scope-leak contract runs over: alice and carol in team:platform, bob in
# team:finance, all three in org:acme; dave in no team and no org; root, the admin, in none.
TEAM_PERSONS: tuple[Person, ...] = (
    ALICE_PERSON,
    BOB_PERSON,
    Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme"),
    Person(person_id="p4", display_name="Dave"),
    Person(person_id="p0", display_name="Root", admin=True),
)


def team_graph() -> ScopeGraph:
    """The scope graph of TEAM_PERSONS."""
    return ScopeGraph.from_persons(TEAM_PERSONS)


def agent_for(person_id: str) -> Principal:
    return Principal(id=f"agent:{person_id}", person_id=person_id, kind="agent")


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **kwargs: int) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def make_core(**overrides: Any) -> SignedCore:
    base: dict[str, Any] = dict(
        id=new_item_id(),
        schema_version=SCHEMA_VERSION,
        kind=Kind.FACT,
        claim="Deploys happen on Tuesday.",
        topics=["deploys"],
        project=None,
        scope=Scope(kind="team", id="platform"),
        author=ALICE,
        valid_from=T0,
        valid_from_explicit=False,
        sources=[
            Source(type="session", link="session://1", excerpt="deploys on tuesday", captured_at=T0)
        ],
        extraction_confidence=0.9,
        approval=Approval(approver="p1", approved_at=T0),
        question=None,
    )
    base.update(overrides)
    return SignedCore(**base)


def make_item(status: Status = Status.ACTIVE, **core_overrides: Any) -> Item:
    if status == Status.CANDIDATE and "approval" not in core_overrides:
        core_overrides["approval"] = None
    return Item(core=make_core(**core_overrides), status=status)


def make_key(person_id: str, **overrides: Any) -> KeyRecord:
    """A key record for person_id. The default public key is 32 zero bytes, base64url unpadded.

    key_id is derived from the public key in effect by key_id_for, as an enrolled key's is,
    unless it is overridden.
    """
    public_key: str = overrides.get("public_key", "A" * 43)
    base: dict[str, Any] = dict(
        key_id=key_id_for(public_key),
        person_id=person_id,
        device_label="test",
        public_key=public_key,
        enrolled_at=T0,
    )
    base.update(overrides)
    return KeyRecord(**base)


def make_token(
    kind: Literal["person", "bot"] = "person", person_id: str | None = "p1", **overrides: Any
) -> TokenRecord:
    """A token issued at T0: a person token bound to person_id, or a bot bound to team:platform.

    A bot takes person_id=None. The owner is person_id, or p1 for a bot; the secret hash is
    synthetic.
    """
    base: dict[str, Any] = dict(
        token_id=new_item_id(),
        secret_hash="0" * 64,
        kind=kind,
        person_id=person_id,
        scopes=[] if kind == "person" else ["team:platform"],
        owner=person_id or "p1",
        label="test",
        issued_at=T0,
    )
    base.update(overrides)
    return TokenRecord(**base)


def make_dispute(item_ids: Sequence[str] | None = None, **overrides: Any) -> Dispute:
    """An open team:platform dispute owned by p1 over item_ids (two fresh ids by default)."""
    base: dict[str, Any] = dict(
        id=new_item_id(),
        scope="team:platform",
        item_ids=list(item_ids) if item_ids is not None else [new_item_id(), new_item_id()],
        owner="p1",
        opened_at=T0,
    )
    base.update(overrides)
    return Dispute(**base)
