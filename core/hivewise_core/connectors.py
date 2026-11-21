"""Connector SDK: what every source hands the harvest pipeline."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal, Protocol, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# The kinds a team source hands over: a speaker's words arrive only as segments.
TEAM_KINDS = frozenset({"meeting", "slack"})


class Segment(BaseModel):
    """One turn of a team document: what one speaker or author said, as the source names them.

    `speaker` is a structured field, exempt from name redaction because attribution depends on
    it; it never reaches a model as text (the pipeline replaces it with a label).

    `slack_user` is the author's Slack user id, set only by the Slack connector. It labels the
    author and links it to a person only through a linked Slack id (ruling R2-1); it never
    reaches a model either, since a labelled segment carries only its label and text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    speaker: str | None = None
    text: str
    slack_user: str | None = None


class Document(BaseModel):
    """One unit of source text, such as a session or a memory file, with where it came from.

    A member's document carries `text`. A team document (`TEAM_KINDS`) carries `segments` and
    an empty `text`, so a speaker's words reach the pipeline only as segments.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector: str
    link: str
    kind: Literal["session_facets", "session_native", "memory", "meeting", "slack"]
    text: str
    segments: list[Segment] = []
    participants: list[str] = []
    captured_at: AwareDatetime
    started_at: AwareDatetime | None = None
    project: str | None = None
    scope_hint: str | None = None
    metadata: dict[str, str] = {}

    @model_validator(mode="after")
    def _segments_or_text(self) -> Self:
        if self.segments and self.text != "":
            raise ValueError("a document with segments carries no text")
        if self.kind in TEAM_KINDS and not self.segments:
            raise ValueError("a team document needs segments")
        return self


class FetchResult(BaseModel):
    """One batch from a connector.

    ``next_cursor`` describes the source just after the last returned document, so a harvester
    that stores it after queuing the batch resumes with the next one. A batch with no documents
    never moves it past a document it did not return.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    documents: list[Document]
    next_cursor: str | None
    waiting: int = Field(default=0, ge=0)  # seen but not yet eligible
    ignored: int = Field(default=0, ge=0)  # seen, eligible, but nothing to harvest (R45)
    retrying: int = Field(default=0, ge=0)  # seen, but could not be read: tried again (I-2)


class Connector(Protocol):
    name: str

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult: ...


def document_key(link: str) -> str:
    """The short stable key that names a document in logs, files and the review queue."""
    return hashlib.sha256(link.encode()).hexdigest()[:10]
