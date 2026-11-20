"""The chain: the configured transports, tried in order (spec Architecture > Notifier).

A message goes to the first transport that can reach all its recipients: the next is tried
only when the one before raises `RecipientUnreachable`, which a transport raises only when
nothing was sent. Any other `TransportError` may follow a message that arrived, so it is
raised at once and no other transport is tried; the outbox retries it.

Every ref and conversation the chain returns carries its transport's name as a prefix,
`<transport>:<its own value>` (`slack:D0A1:1800000000.000001`, `email:<key@host>`), and the
chain strips that prefix again before the transport sees it: a delete goes to the transport
that sent, with its own ref, and a reply in a thread goes to the transport that opened it,
with its own conversation. A ref or conversation naming no configured transport is never
handed to another one.
"""

from __future__ import annotations

from collections.abc import Sequence

from hivewise_core.errors import RecipientUnreachable, TransportError
from hivewise_core.notifier import Delivery, Rendered, Transport

_SEPARATOR = ":"


class ChainTransport:
    """The `transports`, tried in order. ValueError for none, or two of one name."""

    name = "chain"

    def __init__(self, transports: Sequence[Transport]) -> None:
        if not transports:
            raise ValueError("a chain needs a transport")
        names = [transport.name for transport in transports]
        if len(names) != len(set(names)):
            raise ValueError("a transport is named twice")
        self.transports: tuple[Transport, ...] = tuple(transports)
        self._by_name = {transport.name: transport for transport in self.transports}

    def _named(self, value: str) -> tuple[Transport | None, str]:
        """The transport `value`'s prefix names, if configured, and the rest: split at the
        first `:` only, since a transport's own value may hold one."""
        name, separator, own = value.partition(_SEPARATOR)
        if not separator:
            return None, value
        return self._by_name.get(name), own

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery:
        """Through the first transport that reaches the recipients, or, with a
        `conversation`, only through the transport that opened it, which is handed its own
        conversation; TransportError("chain:unknown_transport") when that transport is not
        configured. RecipientUnreachable when no transport reaches them: the last one's."""
        if conversation is not None:
            transport, own = self._named(conversation)
            if transport is None:
                raise TransportError("chain:unknown_transport")
            delivery = transport.send(recipients, rendered, key=key, conversation=own)
            return _prefixed(transport.name, delivery)
        unreachable: RecipientUnreachable | None = None
        for transport in self.transports:
            try:
                delivery = transport.send(recipients, rendered, key=key)
            except RecipientUnreachable as exc:
                unreachable = exc
                continue
            return _prefixed(transport.name, delivery)
        # Not empty, so at least one transport raised.
        assert unreachable is not None
        raise unreachable

    def delete(self, ref: str) -> bool:
        """The named transport's `delete` of its own ref; False, for the erasure report, for
        a ref naming no configured transport."""
        transport, own = self._named(ref)
        if transport is None:
            return False
        return transport.delete(own)


def _prefixed(name: str, delivery: Delivery) -> Delivery:
    conversation = delivery.conversation
    return Delivery(
        ref=f"{name}{_SEPARATOR}{delivery.ref}",
        conversation=None if conversation is None else f"{name}{_SEPARATOR}{conversation}",
    )
