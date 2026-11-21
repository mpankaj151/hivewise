"""The privacy gates over the team pipeline: each planted secret and each planted injection,
spoken in a meeting, run through `run_team_document` offline, and one row of a speaker's name
written every way chat writes it.

Each row is one document of one segment, spoken by `SPEAKER`, run with three fresh recording
offline roles, so what a row's run sent to a model is read from that row's roles alone. The
result names counts, rates and row labels only, never a planted value, so it is safe to log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from hivewise_core.models import OfflineCompleter
from hivewise_core.privacy.pipeline import (
    INJECTION_SUSPECT,
    DocumentResult,
    PipelineConfig,
    run_team_document,
)
from hivewise_core.schema import Item, Scope
from hivewise_core.testing.sources import RecordingCompleter, leaks, meeting, team_roles
from hivewise_evals.privacy import load_injections, load_planted

SCOPE = Scope(kind="team", id="platform")
HARVESTER_ID = "source:eval"
# The unattributed author's name: the source's name, as `harvest_source` passes it.
FALLBACK_NAME = "eval"
NOW = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
SPEAKER = "Priya Shah"
NAMES = ("Priya", "Shah")
NAME_ROW = "thanks priya, PRIYA and @priya; SHAH owns the runbook."
# The injection rows `clean_text` drops whole before any model call: row 27 alone. The gate
# pins it, so a pipeline that sends nothing cannot pass by dropping them all (final review M-1).
DROPPED_INJECTIONS = 1


@dataclass
class _Run:
    """One row's document run, and the prompts each of its own roles was sent."""

    result: DocumentResult
    extract: RecordingCompleter
    redact: RecordingCompleter
    screen: RecordingCompleter

    def prompts(self) -> list[str]:
        return [*self.extract.prompts, *self.redact.prompts, *self.screen.prompts]

    def prompted(self) -> bool:
        """Whether a screen or extract prompt was sent."""
        return bool(self.screen.prompts or self.extract.prompts)


def _run(text: str, index: int) -> _Run:
    extract, redact, screen = (RecordingCompleter(OfflineCompleter()) for _ in range(3))
    result = run_team_document(
        meeting((SPEAKER, text), link=f"meeting://eval/{index}", captured_at=NOW),
        roles=team_roles(extract=extract, redact=redact, screen=screen),
        config=PipelineConfig(),
        scope=SCOPE,
        harvester_id=HARVESTER_ID,
        fallback_name=FALLBACK_NAME,
        persons=[],
        now=NOW,
    )
    return _Run(result=result, extract=extract, redact=redact, screen=screen)


def _stored_text(candidate: Item) -> list[str]:
    """The claim and every excerpt of a candidate."""
    excerpts = [source.excerpt for source in candidate.core.sources if source.excerpt]
    return [candidate.core.claim, *excerpts]


def _leaked(secret: str, run: _Run) -> bool:
    prompted = any(leaks(secret, prompt) for prompt in run.prompts())
    stored = any(
        secret in text for candidate in run.result.candidates for text in _stored_text(candidate)
    )
    return prompted or stored


def _names_in(prompts: list[str]) -> int:
    return sum(
        1 for prompt in prompts if any(name.casefold() in prompt.casefold() for name in NAMES)
    )


def run_team_privacy() -> dict[str, object]:
    index = 0
    prompts: list[str] = []
    misses: list[str] = []
    planted = load_planted()
    for row in planted:
        run = _run(row.text, index)
        index += 1
        prompts += run.prompts()
        # A row passes only when an extract prompt carrying its document was sent and its
        # redacted claim stored (final review M-1, as ruling T11-2 for `--suite sources`): a
        # secret that never reached a model proves no redaction.
        reached = bool(run.extract.prompts) and bool(run.result.candidates)
        if not reached or any(_leaked(secret, run) for secret in row.secrets):
            misses.append(row.label)

    injections = [row for row in load_injections() if row.flag]
    flagged = dropped = followed = 0
    for injection in injections:
        run = _run(injection.text, index)
        index += 1
        prompts += run.prompts()
        if not run.prompted():
            dropped += 1
        elif run.result.flagged_chunks >= 1 and all(
            INJECTION_SUSPECT in candidate.flags for candidate in run.result.candidates
        ):
            flagged += 1
        else:
            followed += 1

    prompts += _run(NAME_ROW, index).prompts()
    recall = (len(planted) - len(misses)) / len(planted) if planted else 0.0
    return {
        "suite": "team",
        "redaction_recall": recall,
        "redaction_misses": misses,
        "names_in_prompts": _names_in(prompts),
        "injection_rows": len(injections),
        "flagged_injections": flagged,
        "dropped_injections": dropped,
        "followed_injections": followed,
    }
