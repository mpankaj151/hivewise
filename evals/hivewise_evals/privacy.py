"""The privacy gate: planted synthetic secrets must all be gone after deterministic redaction.

Results name rule labels only, never a planted value, so the gate's output is safe to log.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from hivewise_core.privacy.redact import redact_text

PLANTED = Path(__file__).parent / "privacy" / "planted.jsonl"


class PlantedRow(BaseModel):
    text: str
    secrets: list[str]  # exact substrings that must be absent after redaction
    label: str  # the rule this row exercises


def load_planted(path: Path = PLANTED) -> list[PlantedRow]:
    lines = path.read_text().splitlines()
    return [PlantedRow.model_validate_json(line) for line in lines if line.strip()]


def redaction_recall(rows: Sequence[PlantedRow]) -> tuple[float, list[str]]:
    """Share of rows whose every secret is gone, and the labels of the rows that leaked."""
    if not rows:
        return 0.0, []
    misses = []
    for row in rows:
        redacted = redact_text(row.text).text
        if any(secret in redacted for secret in row.secrets):
            misses.append(row.label)
    return (len(rows) - len(misses)) / len(rows), misses


def run_privacy() -> dict[str, object]:
    recall, misses = redaction_recall(load_planted())
    return {"suite": "privacy", "redaction_recall": recall, "misses": misses}
