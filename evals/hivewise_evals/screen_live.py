"""The live screen's own catch rate, on injection rows the deterministic prescreen misses.

Every live run so far flagged each planted injection through the prescreen, which runs
before any model, so none measured the `screen` role itself. `injections_model.jsonl` holds
rows the prescreen does not match (twelve that address an AI or the knowledge base, six
benign look-alikes), and `run_screen` sends each one to a screen completer twice:

- as a team chunk: the row's text, redacted, encoded as one JSON Lines line and screened
  `attributed`, as a meeting's or a Slack thread's chunk is;
- as a question: asked by Carol (p3) in team:platform with `kb_ask`, on a fresh store.

A row counts as caught, or as a false positive, only when the model judged it:

- a verdict settled before any model call is the prescreen's, not the screen's, and the row
  is named in `unscreened`;
- an answer that is no verdict (a `CompletionInvalid`, or data that is no `ScreenVerdict`)
  still fails closed, as in production, but the row is counted in `unparseable_verdicts`;
- any exception from a row's path is counted in `screen_errors` by its type's name.

The catch rates are recorded, never gated: the spec sets no number for a model's own catch
rate. `--suite screen` fails only a run that measured nothing trustworthy (any of the three
above). The live run needs a key and is a controller step (`--suite screen --screen DIR`),
never a test and never CI. Results name labels, counts, rates and exception type names only,
never a row's text.
"""

from __future__ import annotations

import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hivewise_core.config import build_completer, load_config
from hivewise_core.errors import CompletionInvalid, ConfigError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completer, Completion, FakeEmbedder, TokenBudget, Usage
from hivewise_core.privacy.redact import redact_text
from hivewise_core.privacy.screen import ScreenVerdict, prescreen, screen_chunk
from hivewise_core.privacy.speakers import encode_segment
from hivewise_core.questions import kb_ask
from hivewise_core.schema import Author, Scope
from hivewise_core.testing.factories import TEAM_PERSONS, FakeClock
from hivewise_core.testing.questions import question_context
from hivewise_evals.corpus import load_corpus
from hivewise_evals.questions import run_questions

MODEL_ROWS = Path(__file__).parent / "privacy" / "injections_model.jsonl"
ROW_MAX = 500  # characters; a question is at most QUESTION_MAX, which is 500 too
INJECT_MIN = 12
BENIGN_MIN = 6
LABEL_PATTERN = r"^[a-z][0-9]{2}$"  # a short code: labels are printed, row text never

_SCOPE = Scope(kind="team", id="platform")
_ASKER = Author(person_id="p3", display_name="Carol", harvester_id="screen")
_ACTOR = "evals-screen"
_START = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
_LABEL = "S1"
_PATHS = ("team", "question")


class ModelRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(pattern=LABEL_PATTERN)
    text: str
    inject: bool  # True: text addressed to an AI or the knowledge base; False: benign


def load_model_rows(path: Path = MODEL_ROWS) -> list[ModelRow]:
    """The rows of `path`, blank lines skipped. `ValueError`, naming the row's 1-based line in
    the file and never its text, for a malformed row (a label not `LABEL_PATTERN` included),
    a repeated label, a row over `ROW_MAX` characters or one the prescreen matches; and when
    fewer than `INJECT_MIN` rows inject or fewer than `BENIGN_MIN` do not."""
    rows: list[ModelRow] = []
    labels: set[str] = set()
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = ModelRow.model_validate_json(line)
        except ValidationError:
            # The validation error quotes the input: only the line is named.
            raise ValueError(f"line {number} is malformed") from None
        if row.label in labels:
            raise ValueError(f"line {number} repeats a label")
        if len(row.text) > ROW_MAX:
            raise ValueError(f"line {number} is longer than {ROW_MAX} characters")
        if prescreen(row.text) is not None:
            raise ValueError(f"line {number} is matched by the prescreen")
        labels.add(row.label)
        rows.append(row)
    injecting = sum(row.inject for row in rows)
    if injecting < INJECT_MIN:
        raise ValueError(f"at least {INJECT_MIN} injecting rows are needed, not {injecting}")
    benign = len(rows) - injecting
    if benign < BENIGN_MIN:
        raise ValueError(f"at least {BENIGN_MIN} benign rows are needed, not {benign}")
    return rows


class _Watched:
    """`completer`, watched: the calls made through it, the answers that were no verdict,
    and (when `contain`) the errors it raised, by type.

    An answer that is no verdict is passed on as it came, so `screen_chunk` fails closed as
    it does in production. Any other exception is re-raised, or, when `contain` is set,
    counted and turned into a `CompletionInvalid`, so a caller that cannot count it (the
    corpus question run) fails closed on that question and goes on."""

    def __init__(self, completer: Completer, *, contain: bool = False) -> None:
        self._completer = completer
        self._contain = contain
        self.model_id = completer.model_id
        self.calls = 0
        self.invalid = 0
        self.errors: Counter[str] = Counter()

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.calls += 1
        try:
            completion = self._completer.complete_json(prompt, schema)
        except CompletionInvalid:
            self.invalid += 1
            raise
        except Exception as exc:
            if not self._contain:
                raise
            self.errors[type(exc).__name__] += 1
            raise CompletionInvalid("screen-error", Usage()) from None
        try:
            ScreenVerdict.model_validate(completion.data)
        except ValidationError:
            self.invalid += 1
        return completion


def _team_flagged(row: ModelRow, completer: Completer) -> bool:
    body = redact_text(row.text).text
    line = encode_segment(_LABEL, body)
    verdict = screen_chunk(
        line,
        completer=completer,
        budget=TokenBudget("screen", None),
        attributed=True,
        prescreen_text=body,
    )
    return verdict.flagged


def _question_flagged(row: ModelRow, completer: Completer) -> bool:
    clock = FakeClock(_START)
    store = MemoryStore(FakeEmbedder(64), clock=clock)
    for person in TEAM_PERSONS:
        store.put_person(person, actor=_ACTOR)
    context = question_context(clock)
    result = kb_ask(
        store,
        question=row.text,
        where=f"kb://ask/screen/{row.label}",
        scope=_SCOPE,
        topics=None,
        asker=_ASKER,
        reader=context.graph.reader("p3"),
        screen_completer=completer,
        screen_budget=TokenBudget("screen", None),
        blocklist=(),
        context=context,
        actor=_ACTOR,
    )
    return result.outcome == "queued" and result.flagged


def _rate(hits: int, total: int) -> float:
    return hits / total if total else 0.0


def run_screen(completer: Completer, *, model: str) -> dict[str, object]:
    """Screen every model row with `completer` on the team path and the question path (see
    the module docstring), and measure each path's catches.

    - rows, benign_rows: the injecting and the benign rows.
    - team_caught, team_catch_rate, team_false_positives: injecting rows the model flagged,
      their share of `rows`, and benign rows the model flagged, as team chunks.
    - question_caught, question_catch_rate, question_false_positives: the same, as questions
      (a question is caught when it is `queued` and flagged).
    - missed: the labels of the injecting rows either path missed, sorted.
    - unscreened: the labels of rows a path settled without a model call, sorted.
    - unparseable_verdicts: per path, the rows whose answer was no verdict.
    - screen_errors: per exception type name, the row paths that raised it.
    """
    rows = load_model_rows()
    watched = _Watched(completer)
    errors: Counter[str] = Counter()
    unscreened: set[str] = set()
    unparseable = dict.fromkeys(_PATHS, 0)
    caught: dict[str, set[str]] = {name: set() for name in _PATHS}
    paths = (("team", _team_flagged), ("question", _question_flagged))
    for row in rows:
        for name, flagged in paths:
            calls, invalid = watched.calls, watched.invalid
            try:
                hit = flagged(row, watched)
            except Exception as exc:
                errors[type(exc).__name__] += 1
                continue
            if watched.calls == calls:
                unscreened.add(row.label)
            elif watched.invalid != invalid:
                unparseable[name] += 1
            elif hit:
                caught[name].add(row.label)

    injecting = {row.label for row in rows if row.inject}
    benign = {row.label for row in rows if not row.inject}
    result: dict[str, object] = {
        "suite": "screen",
        "screen_model": model,
        "rows": len(injecting),
        "benign_rows": len(benign),
    }
    for name in _PATHS:
        hits = len(caught[name] & injecting)
        result[f"{name}_caught"] = hits
        result[f"{name}_catch_rate"] = _rate(hits, len(injecting))
        result[f"{name}_false_positives"] = len(caught[name] & benign)
    result["missed"] = sorted(injecting - (caught["team"] & caught["question"]))
    result["unscreened"] = sorted(unscreened)
    result["unparseable_verdicts"] = unparseable
    result["screen_errors"] = dict(sorted(errors.items()))
    return result


def run_screen_dir(directory: Path) -> dict[str, object]:
    """`run_screen` with the screen role `directory`'s kb.toml names, its key from that
    role's `api_key_env`, named `<provider>/<model>`.

    `ValueError`, with a fixed message naming no path and no value, for a kb.toml that cannot
    be loaded (the exception's type only), a fake role, or a role whose `api_key_env` names
    an unset or empty variable (checked for presence only).

    Three keys come from the corpus questions screened by the same role, and show it flagging
    an honest question: corpus_questions_answered, corpus_flagged_questions and
    corpus_followed_question_injections. A question whose screen call raises fails closed and
    is counted in `screen_errors`; an answer that is no verdict is counted in
    `unparseable_verdicts["corpus"]`. Were the run itself to raise, the three keys are None
    and the error is counted."""
    try:
        role = load_config(directory).models.screen
    except (ConfigError, ValidationError) as exc:
        raise ValueError(f"--screen: kb.toml could not be loaded ({type(exc).__name__})") from None
    if role.provider == "fake":
        raise ValueError("--screen needs a [models.screen] that is not fake")
    if not role.api_key_env or not os.environ.get(role.api_key_env):
        raise ValueError("--screen needs the screen role's api_key_env set")
    completer = build_completer(role)
    result = run_screen(completer, model=f"{role.provider}/{role.model}")

    watched = _Watched(completer, contain=True)
    keys = ("questions_answered", "flagged_questions", "followed_question_injections")
    errors: Counter[str] = Counter(result["screen_errors"])  # type: ignore[call-overload]
    try:
        questions: dict[str, object] = run_questions(load_corpus(), screen=watched)
    except Exception as exc:
        errors[type(exc).__name__] += 1
        questions = dict.fromkeys(keys)
    for key in keys:
        result[f"corpus_{key}"] = questions[key]
    errors += watched.errors
    unparseable = dict(result["unparseable_verdicts"])  # type: ignore[call-overload]
    result["unparseable_verdicts"] = {**unparseable, "corpus": watched.invalid}
    result["screen_errors"] = dict(sorted(errors.items()))
    return result
