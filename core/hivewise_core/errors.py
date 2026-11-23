"""Exception hierarchy shared by every Hivewise package."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hivewise_core.models import Usage


class HivewiseError(Exception):
    """Base class for every Hivewise error."""


class StoreError(HivewiseError):
    """A store operation could not be completed."""


class NotFound(StoreError):
    """The id does not exist, or the reader may not see it."""


class QuestionNotOpen(StoreError):
    """A confirm or reject of a question that is not active. A StoreError, so the HTTP API
    answers it as any other (409 `{"error": "StoreError"}`); the Slack buttons tell it by
    its type."""


class IdConflict(StoreError):
    """An insert named an id whose row has different signed fields."""


class ErasedPerson(StoreError):
    """A write names a person `forget_person` erased. Its message is fixed and names no one; a
    route answers it as any StoreError."""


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


class PortableError(HivewiseError):
    """An export or import could not be completed. Its message is a fixed phrase, never file
    text."""


class RedactionError(HivewiseError):
    """Deterministic redaction failed; the chunk is dropped and never reaches a model."""


class ConnectorError(HivewiseError):
    """A connector could not read its source. The message is a word of `CONNECTOR_FAILURE`:
    `slack:<word>`, `slack:<method>:<word>` or `meetings:<word>`, each word fixed, Slack's own
    error word or an exception's type, never a path, a name or other server text."""


class TransportError(HivewiseError):
    """A transport could not send or delete a message, which may be tried again.

    The message is a word of `TRANSPORT_FAILURE`: `slack:<word>`, `email:<Type>`,
    `smtp:<word>` or `chain:unknown_transport`, never an address or other server text.
    """


class RecipientUnreachable(TransportError):
    """The transport has no address for the recipient."""


# The fixed vocabularies of `ConnectorError` and `TransportError` messages (final review I-2),
# each `.fullmatch`ed only on a message of at most `FAILURE_MESSAGE_MAX` characters. Linear: a
# method's groups each start with the dot the class before excludes, and no class holds `:`.
CONNECTOR_FAILURE = re.compile(r"(?:slack|meetings):(?:[a-z]+(?:\.[a-zA-Z]+)+:)?[A-Za-z0-9_]{1,64}")
TRANSPORT_FAILURE = re.compile(r"(?:slack|email|smtp|chain):[A-Za-z0-9_]{1,64}")
FAILURE_MESSAGE_MAX = 160


def fixed_message(exc: BaseException) -> str | None:
    """The message of a `ConnectorError` or a `TransportError` when it is a word of its
    vocabulary, else None: a message outside it is never kept, whoever raised it."""
    if isinstance(exc, ConnectorError):
        pattern = CONNECTOR_FAILURE
    elif isinstance(exc, TransportError):
        pattern = TRANSPORT_FAILURE
    else:
        return None
    message = str(exc)
    if len(message) > FAILURE_MESSAGE_MAX or pattern.fullmatch(message) is None:
        return None
    return message


def failure_reason(exc: BaseException) -> str:
    """What a failure is stored and logged as: `<Type>:<fixed message>`
    (`ConnectorError:slack:conversations.history:not_in_channel`), or the type alone."""
    message = fixed_message(exc)
    name = type(exc).__name__
    return name if message is None else f"{name}:{message}"


def failure_type(reason: str | None) -> str | None:
    """The exception type a stored `failure_reason` names, None for None."""
    return None if reason is None else reason.partition(":")[0]
