"""Connector SDK: what every source hands the harvest pipeline."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class Document(BaseModel):
    """One unit of source text, such as a session or a memory file, with where it came from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector: str
    link: str
    kind: Literal["session_facets", "session_native", "memory"]
    text: str
    participants: list[str] = []
    captured_at: AwareDatetime
    started_at: AwareDatetime | None = None
    project: str | None = None
    scope_hint: str | None = None
    metadata: dict[str, str] = {}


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


class Connector(Protocol):
    name: str

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult: ...


def document_key(link: str) -> str:
    """The short stable key that names a document in logs, files and the review queue."""
    return hashlib.sha256(link.encode()).hexdigest()[:10]
