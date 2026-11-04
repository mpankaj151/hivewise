"""Item <-> Postgres row conversion. The signed core travels as JSONB plus indexed columns.

JSON values are written as JSON text through an explicit `::jsonb` cast in each statement, and
read back as the dicts and lists psycopg has already parsed. Datetimes go in and come out as
aware datetimes.
"""

from __future__ import annotations

import json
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
    search_tokens,
)


def search_text(core: SignedCore) -> str:
    """The text the keyword index holds: the claim's and the topics' `search_tokens`, joined
    by spaces, the words SQLite's unicode61 tokenizer would index. Postgres's own parser then
    only ever sees plain words: left to itself it keeps a hostname, path, email or version as
    one lexeme, and the `simple` configuration never folds a diacritic."""
    words = [
        *search_tokens(core.claim),
        *(w for topic in core.topics for w in search_tokens(topic)),
    ]
    return " ".join(words)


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
        "valid_from": core.valid_from,
        "valid_to": item.valid_to,
        "trust": item.trust,
        "flags_json": json.dumps(item.flags),
        "ingested_at": item.ingested_at,
        "question_state_json": (
            item.question_state.model_dump_json() if item.question_state else None
        ),
        "search_text": search_text(core),
    }


def row_to_item(
    row: dict[str, Any],
    links: list[Link],
    merged: list[MergedSource],
    corroborations: list[Corroboration],
) -> Item:
    question_state = row["question_state_json"]
    return Item(
        core=SignedCore.model_validate(row["core_json"]),
        signature=row["signature"],
        signer_key_id=row["signer_key_id"],
        status=Status(row["status"]),
        valid_to=row["valid_to"],
        links=links,
        merged_sources=merged,
        corroborated_by=corroborations,
        trust=row["trust"],
        flags=row["flags_json"],
        ingested_at=row["ingested_at"],
        question_state=(
            QuestionState.model_validate(question_state) if question_state is not None else None
        ),
    )
