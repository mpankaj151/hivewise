"""A transport for tests: it records what it sends and deletes, deduplicates by key, and
fails or crashes on cue. No test calls a real transport."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import BaseModel

from hivewise_core.config import NotifierConfig, SourceConfig
from hivewise_core.notifier import Delivery, DeliveryReport, Rendered, Transport, deliver_due
from hivewise_core.store import Store
from hivewise_core.testing.sources import source_config

# The server's [[sources]] every delivery test passes unless it names its own: the standing one.
STANDING_SOURCES: tuple[SourceConfig, ...] = (source_config(),)


class Sent(BaseModel):
    recipients: list[str]
    rendered: Rendered
    key: str
    conversation: str | None


class FakeTransport:
    """A `Transport` named "fake".

    `failures` and `delete_failures` are raised, and removed, one per call while they are
    not empty. `before_send` is called with the key before anything else; `after_send` with
    the key after a new `Sent` is appended and before its `Delivery` is returned, standing
    for a crash between the send and the write. A key already sent returns its first
    `Delivery` again and counts a duplicate.
    """

    name = "fake"

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.deleted: list[str] = []
        self.duplicates = 0
        self.failures: list[Exception] = []
        self.delete_failures: list[Exception] = []
        self.undeletable = False
        self.before_send: Callable[[str], None] | None = None
        self.after_send: Callable[[str], None] | None = None
        self._by_key: dict[str, Delivery] = {}

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery:
        if self.before_send is not None:
            self.before_send(key)
        if self.failures:
            raise self.failures.pop(0)
        known = self._by_key.get(key)
        if known is not None:
            self.duplicates += 1
            return known
        self.sent.append(
            Sent(recipients=list(recipients), rendered=rendered, key=key, conversation=conversation)
        )
        n = len(self.sent)
        if conversation is None and len(recipients) > 1:
            conversation = f"conv-{n}"
        delivery = Delivery(ref=f"fake-{n}", conversation=conversation)
        self._by_key[key] = delivery
        if self.after_send is not None:
            self.after_send(key)
        return delivery

    def delete(self, ref: str) -> bool:
        if self.delete_failures:
            raise self.delete_failures.pop(0)
        if self.undeletable:
            return False
        self.deleted.append(ref)
        return True


def deliver(
    store: Store,
    transport: Transport,
    now: datetime,
    settings: NotifierConfig | None = None,
    *,
    configs: Sequence[SourceConfig] = STANDING_SOURCES,
    public_url: str = "https://kb.example.test",
) -> DeliveryReport:
    """`deliver_due` through `transport` at `now`, with `settings` (the defaults when None),
    acting as "test"."""
    return deliver_due(
        store,
        transport,
        settings=settings or NotifierConfig(),
        configs=configs,
        public_url=public_url,
        now=now,
        actor="test",
    )
