"""Factories and fixtures shared by the contract suite and package tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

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
from hivewise_core.store import Reader

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)

PLATFORM = Reader(person_id="p1", scopes=frozenset({"person:p1", "team:platform", "org:acme"}))
FINANCE = Reader(person_id="p2", scopes=frozenset({"person:p2", "team:finance", "org:acme"}))
SOLO = Reader(person_id="solo", scopes=None)

ALICE = Author(person_id="p1", display_name="Alice", harvester_id="h1")
BOB = Author(person_id="p2", display_name="Bob", harvester_id="h2")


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
