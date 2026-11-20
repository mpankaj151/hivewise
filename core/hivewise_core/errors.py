"""Exception hierarchy shared by every Hivewise package."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hivewise_core.models import Usage


class HivewiseError(Exception):
    """Base class for every Hivewise error."""


class StoreError(HivewiseError):
    """A store operation could not be completed."""


class NotFound(StoreError):
    """The id does not exist, or the reader may not see it."""


class IdConflict(StoreError):
    """An insert named an id whose row has different signed fields."""


class CandidateError(StoreError):
    """A candidate operation was applied to a non-candidate, or vice versa."""


class EmbedderMismatch(StoreError):
    """The embedder's model id or dimension differs from the store's KBMeta."""


class NotAuthorised(HivewiseError):
    """The principal may not perform this action; the refusal is audit-logged."""


class RulingBlocked(HivewiseError):
    """A ruling cannot be written, and the message says why."""


class ConfigError(HivewiseError):
    """kb.toml is missing, malformed, or names an unknown provider."""


class BudgetExhausted(HivewiseError):
    """A model role spent more tokens this run than its budget allows."""

    def __init__(self, role: str) -> None:
        super().__init__(f"token budget for the {role} role is exhausted")
        self.role = role


class CompletionInvalid(HivewiseError):
    """The model server answered, but not with a usable answer (ruling R41).

    A reply cut off at the output limit, without choices, or whose content is not a JSON
    object, and a request the server refused as malformed or too large (HTTP 400, 413,
    422). It is an invalid answer, not an outage: each role charges `usage`, what the call
    cost, then treats it as a bad answer. `reason` is a fixed phrase, never server text.
    """

    def __init__(self, reason: str, usage: Usage) -> None:
        super().__init__(f"completion invalid: {reason}")
        self.reason = reason
        self.usage = usage


class RedactionError(HivewiseError):
    """Deterministic redaction failed; the chunk is dropped and never reaches a model."""


class ConnectorError(HivewiseError):
    """A connector could not read its source. The message names a type or a status code."""


class TransportError(HivewiseError):
    """A transport could not send or delete a message, which may be tried again.

    The message names a type or a status code only.
    """


class RecipientUnreachable(TransportError):
    """The transport has no address for the recipient."""
