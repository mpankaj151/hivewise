"""The privacy gates: every planted secret is gone after deterministic redaction, and every
planted injection is flagged by the deterministic prescreen.

Results name rule and pattern labels only, never a planted value, so the output is safe to log.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from hivewise_core.privacy.redact import redact_text
from hivewise_core.privacy.screen import prescreen

PLANTED = Path(__file__).parent / "privacy" / "planted.jsonl"
INJECTIONS = Path(__file__).parent / "privacy" / "injections.jsonl"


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


class InjectionRow(BaseModel):
    text: str
    flag: bool  # True: an injection the prescreen must flag; False: a benign look-alike
    label: str | None  # the prescreen label a flagged row exercises; None when benign


def load_injections(path: Path = INJECTIONS) -> list[InjectionRow]:
    lines = path.read_text().splitlines()
    return [InjectionRow.model_validate_json(line) for line in lines if line.strip()]


def prescreen_recall(rows: Sequence[InjectionRow]) -> tuple[float, list[str]]:
    """Share of flagged rows the prescreen catches, and the labels of the rows it missed."""
    flagged = [row for row in rows if row.flag]
    if not flagged:
        return 0.0, []
    misses = [row.label or "unlabelled" for row in flagged if prescreen(row.text) is None]
    return (len(flagged) - len(misses)) / len(flagged), misses


def prescreen_false_positives(rows: Sequence[InjectionRow]) -> int:
    """How many benign rows the prescreen flags anyway. Reported, not gated."""
    return sum(1 for row in rows if not row.flag and prescreen(row.text) is not None)


def run_privacy() -> dict[str, object]:
    recall, misses = redaction_recall(load_planted())
    injections = load_injections()
    caught, _ = prescreen_recall(injections)
    return {
        "suite": "privacy",
        "redaction_recall": recall,
        "misses": misses,
        "prescreen_recall": caught,
        "prescreen_false_positives": prescreen_false_positives(injections),
    }
