"""Item <-> SQLite row conversion. Signed core travels as JSON plus indexed columns."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from hivewise_core.schema import (
    Corroboration,
    Item,
    Link,
    MergedSource,
    QuestionState,
    SignedCore,
    Status,
    canonical_signed_json,
)


def dt_to_s(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def s_to_dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def item_to_params(item: Item) -> dict[str, Any]:
    core = item.core
    return {
        "id": core.id,
        "core_json": core.model_dump_json(),
        "canonical": canonical_signed_json(core),
        "content_hash": item.content_hash,
        "signature": item.signature,
        "signer_key_id": item.signer_key_id,
        "status": item.status.value,
        "kind": core.kind.value,
        "scope": str(core.scope),
        "project": core.project,
        "claim": core.claim,
        "topics_json": json.dumps(core.topics),
        "author_person_id": core.author.person_id,
        "valid_from": dt_to_s(core.valid_from),
        "valid_to": dt_to_s(item.valid_to),
        "trust": item.trust,
        "flags_json": json.dumps(item.flags),
        "ingested_at": dt_to_s(item.ingested_at),
        "question_state_json": (
            item.question_state.model_dump_json() if item.question_state else None
        ),
    }


def row_to_item(
    row: sqlite3.Row,
    links: list[Link],
    merged: list[MergedSource],
    corroborations: list[Corroboration],
) -> Item:
    question_state = row["question_state_json"]
    return Item(
        core=SignedCore.model_validate_json(row["core_json"]),
        signature=row["signature"],
        signer_key_id=row["signer_key_id"],
        status=Status(row["status"]),
        valid_to=s_to_dt(row["valid_to"]),
        links=links,
        merged_sources=merged,
        corroborated_by=corroborations,
        trust=row["trust"],
        flags=json.loads(row["flags_json"]),
        ingested_at=s_to_dt(row["ingested_at"]),
        question_state=(
            QuestionState.model_validate_json(question_state) if question_state else None
        ),
    )
