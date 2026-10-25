"""Exception hierarchy shared by every Hivewise package."""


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


class ConfigError(HivewiseError):
    """kb.toml is missing, malformed, or names an unknown provider."""


class BudgetExhausted(HivewiseError):
    """A model role spent more tokens this run than its budget allows."""

    def __init__(self, role: str) -> None:
        super().__init__(f"token budget for the {role} role is exhausted")
        self.role = role


class RedactionError(HivewiseError):
    """Deterministic redaction failed; the chunk is dropped and never reaches a model."""
