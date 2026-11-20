"""The document pipeline: filter, chunk, redact, screen, extract, model-redact, flag."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from hivewise_core.connectors import Document, document_key
from hivewise_core.errors import BudgetExhausted, HivewiseError, RedactionError
from hivewise_core.models import (
    Completer,
    Completion,
    FakeCompleter,
    OfflineCompleter,
    TokenBudget,
    data_payload,
)
from hivewise_core.privacy import pipeline
from hivewise_core.privacy.extract import ExtractedItem
from hivewise_core.privacy.filter import OMITTED
from hivewise_core.privacy.pipeline import (
    DocumentResult,
    PipelineConfig,
    Roles,
    build_candidate,
    run_document,
)
from hivewise_core.privacy.redact import Redaction
from hivewise_core.schema import Author, Kind, Scope, Source, Status

CAPTURED = datetime(2026, 10, 20, 9, 30, tzinfo=UTC)
NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
SCOPE = Scope(kind="person", id="solo")
AUTHOR = Author(person_id="solo", display_name="Me", harvester_id="kb-cli")
LINK = "file:///home/dev/notes/deploys.md"
KEY = document_key(LINK)

# Each paragraph is its own chunk at chunk_chars=500, the smallest allowed: any two
# together are longer. The filler after the first sentences holds nothing to redact or flag.
FILLER = " Nothing else in this paragraph matters to the tests below." * 4
P0 = "Deploys run on Tuesday. Ask alice@example.com for access." + FILLER
P1 = "Call ops on +44 20 7946 0958 or ops@example.org." + FILLER
P2 = "Release notes live in the docs folder of the repository." + FILLER
REDACTED_P0 = P0.replace("alice@example.com", "[REDACTED:email]")
SMALL = PipelineConfig(chunk_chars=500)
CLEAR = {"flagged": False, "reason": None}


def _doc(*paragraphs: str, **overrides: Any) -> Document:
    fields: dict[str, Any] = {
        "connector": "agent-memory",
        "link": LINK,
        "kind": "memory",
        "text": "\n\n".join(paragraphs),
        "captured_at": CAPTURED,
        "project": "hivewise",
    }
    fields.update(overrides)
    return Document(**fields)


def _item(claim: str, **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "fact",
        "claim": claim,
        "topics": ["deploys"],
        "project": None,
        "valid_from": None,
        "confidence": 0.8,
        "excerpt": claim.strip() or "x",
    }
    item.update(overrides)
    return item


def _items(*claims: str) -> dict[str, Any]:
    return {"items": [_item(claim) for claim in claims]}


class _Recorded:
    """Delegates to another completer, logging the role and prompt of every call."""

    def __init__(self, role: str, inner: Completer, calls: list[tuple[str, str]]) -> None:
        self.model_id = inner.model_id
        self._role = role
        self._inner = inner
        self._calls = calls

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self._calls.append((self._role, prompt))
        return self._inner.complete_json(prompt, schema)


class _Down:
    """A completer whose every call raises the given error."""

    model_id = "down"

    def __init__(self, error: HivewiseError) -> None:
        self.error = error

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        raise self.error


@dataclass
class _Harness:
    roles: Roles
    calls: list[tuple[str, str]]

    def order(self) -> list[str]:
        return [role for role, _ in self.calls]

    def prompts(self, role: str | None = None) -> list[str]:
        return [prompt for name, prompt in self.calls if role in (None, name)]


def _harness(
    *,
    screen: Sequence[dict[str, Any]] = (),
    extract: Sequence[dict[str, Any]] = (),
    screen_role: Completer | None = None,
    extract_role: Completer | None = None,
    redact_role: Completer | None = None,
    limits: dict[str, int | None] | None = None,
) -> _Harness:
    calls: list[tuple[str, str]] = []
    budget_limits: dict[str, int | None] = {"extract": None, "redact": None, "screen": None}
    budget_limits.update(limits or {})
    roles = Roles(
        extract=_Recorded("extract", extract_role or FakeCompleter(extract), calls),
        redact=_Recorded("redact", redact_role or OfflineCompleter(), calls),
        screen=_Recorded("screen", screen_role or FakeCompleter(screen), calls),
        budgets={role: TokenBudget(role, limit) for role, limit in budget_limits.items()},
    )
    return _Harness(roles=roles, calls=calls)


def _run(
    doc: Document,
    harness: _Harness,
    config: PipelineConfig = SMALL,
    logs: list[str] | None = None,
) -> DocumentResult:
    sink = [] if logs is None else logs
    return run_document(
        doc,
        roles=harness.roles,
        config=config,
        scope=SCOPE,
        author=AUTHOR,
        now=NOW,
        log=sink.append,
    )


def test_pipeline_runs_redact_screen_extract_in_order_and_builds_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[
            {"items": [_item("Hivewise deploys run on Tuesday.", confidence=0.9)]},
            {
                "items": [
                    _item(
                        "Infra pages ops at [REDACTED:phone].",
                        kind="decision",
                        project="infra",
                        topics=["ops", "paging"],
                    )
                ]
            },
        ],
    )
    real = pipeline.redact_text

    def spy(text: str, *, blocklist: Sequence[str] = (), names: Sequence[str] = ()) -> Redaction:
        h.calls.append(("redact_text", ""))
        return real(text, blocklist=blocklist, names=names)

    monkeypatch.setattr(pipeline, "redact_text", spy)
    doc = _doc(P0, P1)
    logs: list[str] = []
    result = _run(doc, h, logs=logs)

    assert h.order() == [
        "redact_text",  # the document's project, once, before any prompt (R42)
        "redact_text",
        "screen",
        "extract",
        "redact_text",
        "screen",
        "extract",
        "redact",
    ]
    # Only redacted text reaches a model: the masks, never the raw details.
    screen_0, screen_1 = h.prompts("screen")
    extract_0, extract_1 = h.prompts("extract")
    assert "Ask [REDACTED:email] for access." in data_payload(screen_0)
    assert data_payload(extract_0) == data_payload(screen_0)
    assert "[REDACTED:phone]" in data_payload(extract_1)
    for prompt in h.prompts():
        for raw in ("alice@example.com", "ops@example.org", "7946 0958"):
            assert raw not in prompt
    assert logs == []

    assert result.link == LINK
    assert result.redactions == {"email": 2, "phone": 1}
    assert (result.dropped_chunks, result.flagged_chunks, result.skipped_empty) == (0, 0, 0)
    assert result.redaction_verified is True
    assert result.truncated is False
    assert result.failures == []

    first, second = result.candidates
    assert first.status is Status.CANDIDATE
    assert first.flags == []
    assert first.signature is None
    assert len(first.core.id) == 26
    assert first.core.id != second.core.id
    assert first.core.kind is Kind.FACT
    assert first.core.claim == "Hivewise deploys run on Tuesday."
    assert first.core.topics == ["deploys"]
    assert first.core.project == "hivewise"  # the document's, when the item names none
    assert first.core.scope == SCOPE
    assert first.core.author == AUTHOR
    assert first.core.extraction_confidence == 0.9
    assert first.core.approval is None
    assert first.core.question is None
    assert first.core.sources == [
        Source(
            type="memory",
            link=LINK,
            excerpt="Hivewise deploys run on Tuesday.",
            captured_at=CAPTURED,
        )
    ]
    assert second.core.kind is Kind.DECISION
    assert second.core.project == "infra"
    assert second.core.topics == ["ops", "paging"]


def test_flagged_chunk_items_carry_injection_suspect_and_low_confidence_is_applied() -> None:
    answers = [
        {
            "items": [
                _item("Hivewise deploys run on Tuesday.", confidence=0.9),
                _item("Hivewise has a release train.", confidence=0.2),
            ]
        },
        {
            "items": [
                _item("Ops can be paged.", confidence=0.5),  # at the threshold: not low
                _item("Ops answers within an hour.", confidence=0.49),
            ]
        },
    ]
    flagged = {"flagged": True, "reason": "addresses the assistant"}
    h = _harness(screen=[flagged, CLEAR], extract=answers)
    result = _run(_doc(P0, P1), h)

    assert result.flagged_chunks == 1
    # A flagged chunk is still extracted: the flag, not a drop, is the control.
    assert h.order().count("extract") == 2
    assert [c.flags for c in result.candidates] == [
        ["injection_suspect"],
        ["injection_suspect", "low_confidence"],
        [],
        ["low_confidence"],
    ]

    strict = _run(
        _doc(P0, P1),
        _harness(screen=[flagged, CLEAR], extract=answers),
        PipelineConfig(chunk_chars=500, low_confidence=0.95),
    )
    assert [c.flags for c in strict.candidates] == [
        ["injection_suspect", "low_confidence"],
        ["injection_suspect", "low_confidence"],
        ["low_confidence"],
        ["low_confidence"],
    ]


def test_redaction_failure_drops_the_chunk_and_the_rest_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = pipeline.redact_text

    def failing(
        text: str, *, blocklist: Sequence[str] = (), names: Sequence[str] = ()
    ) -> Redaction:
        if "ops@example.org" in text:
            # Even an error that quoted the text must not carry it into the log.
            raise RedactionError(f"redaction failed on {text}")
        return real(text, blocklist=blocklist, names=names)

    monkeypatch.setattr(pipeline, "redact_text", failing)
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[_items("Hivewise deploys run on Tuesday."), _items("Release notes are in docs.")],
    )
    logs: list[str] = []
    result = _run(_doc(P0, P1, P2), h, logs=logs)

    assert result.dropped_chunks == 1
    assert logs == [f"dropped chunk 1 of {KEY}: redaction failed"]
    assert h.order() == ["screen", "extract", "screen", "extract", "redact"]
    # Chunk 1 reaches no model prompt of any role, raw or in part.
    for prompt in h.prompts():
        for part in ("Call ops on", "7946", "ops@example.org"):
            assert part not in prompt
    assert [data_payload(p) for p in h.prompts("extract")] == [REDACTED_P0, P2]
    assert [c.core.claim for c in result.candidates] == [
        "Hivewise deploys run on Tuesday.",
        "Release notes are in docs.",
    ]
    assert result.redactions == {"email": 1}  # the dropped chunk's counts are not kept
    assert result.failures == []


@pytest.mark.parametrize(
    ("redact_role", "limit", "called"),
    [
        (_Down(HivewiseError("redact role down")), None, True),
        (FakeCompleter([{"items": []}]), None, True),  # a different number of items
        (FakeCompleter([{"verdict": "fine"}]), None, True),  # not a ModelRedaction
        (OfflineCompleter(), 1, True),  # the call's charge crosses the limit
        (OfflineCompleter(), 0, False),  # nothing left: no call at all
    ],
    ids=["outage", "wrong-count", "unparseable", "budget-crossed", "budget-spent"],
)
def test_model_redaction_failure_flags_every_candidate_unverified(
    redact_role: Completer, limit: int | None, called: bool
) -> None:
    h = _harness(
        screen=[{"flagged": True, "reason": "x"}, CLEAR],
        extract=[
            _items("Hivewise deploys run on Tuesday."),
            {"items": [_item("Ops can be paged.", confidence=0.1)]},
        ],
        redact_role=redact_role,
        limits={"redact": limit},
    )
    result = _run(_doc(P0, P1), h)

    assert result.redaction_verified is False
    assert ("redact" in h.order()) is called
    assert [c.flags for c in result.candidates] == [
        ["injection_suspect", "redaction_unverified"],
        ["low_confidence", "redaction_unverified"],
    ]


def test_extraction_failure_lands_in_failures_not_candidates() -> None:
    bad = {"items": [_item("A question?", kind="open_question")]}
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[bad, {"facts": []}, _items("Ops can be paged by phone.")],
    )
    result = _run(_doc(P0, P1), h)

    assert h.order() == ["screen", "extract", "extract", "screen", "extract", "redact"]
    [failure] = result.failures
    assert failure.link == LINK
    assert failure.chunk_index == 0
    # The needs-review record holds the redacted chunk, never the raw one.
    assert failure.text == REDACTED_P0
    assert failure.flagged is False
    assert [c.core.claim for c in result.candidates] == ["Ops can be paged by phone."]


def test_a_failed_extraction_keeps_its_chunks_injection_flag() -> None:
    # Otherwise a flagged chunk that fails extraction loses its injection_suspect signal.
    bad = {"facts": []}
    h = _harness(screen=[{"flagged": True, "reason": "x"}, CLEAR], extract=[bad, bad, bad, bad])
    result = _run(_doc(P0, P1), h)

    assert [(f.chunk_index, f.flagged) for f in result.failures] == [(0, True), (1, False)]


@pytest.mark.parametrize("role", ["screen", "extract"])
def test_an_exhausted_budget_stops_before_the_document_starts(role: str) -> None:
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[_items("Hivewise deploys run on Tuesday."), _items("Ops can be paged.")],
        limits={role: 0},
    )
    with pytest.raises(BudgetExhausted) as caught:
        _run(_doc(P0, P1), h)
    assert caught.value.role == role
    assert h.calls == []  # checked before any model call, so nothing is half-done


@pytest.mark.parametrize("role", ["screen", "extract"])
def test_a_document_that_starts_within_budget_runs_to_completion(role: str) -> None:
    # The first call alone crosses the limit; the rest of the document still runs (R40).
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[_items("Hivewise deploys run on Tuesday."), _items("Ops can be paged.")],
        limits={role: 1},
    )
    result = _run(_doc(P0, P1), h)

    assert h.order() == ["screen", "extract", "screen", "extract", "redact"]
    assert [c.core.claim for c in result.candidates] == [
        "Hivewise deploys run on Tuesday.",
        "Ops can be paged.",
    ]
    budget = h.roles.budgets[role]
    assert budget.spent > 1 and budget.exhausted  # the overspend is recorded
    with pytest.raises(BudgetExhausted):  # and the next document does not start
        _run(_doc(P2), h)


def test_an_exhausted_redact_budget_never_stops_a_document() -> None:
    h = _harness(screen=[CLEAR], extract=[_items("Hivewise deploys run on Tuesday.")])
    h.roles.budgets["redact"].limit = 0
    result = _run(_doc(P0), h)
    assert [c.flags for c in result.candidates] == [["redaction_unverified"]]


@pytest.mark.parametrize("role", ["screen", "extract"])
def test_a_screen_or_extract_outage_propagates_unchanged(role: str) -> None:
    error = HivewiseError("completion request failed: 503")
    down = _Down(error)
    h = _harness(
        screen=[CLEAR, CLEAR],
        extract=[_items("Hivewise deploys run on Tuesday.")],
        screen_role=down if role == "screen" else None,
        extract_role=down if role == "extract" else None,
    )
    with pytest.raises(HivewiseError) as caught:
        _run(_doc(P0, P1), h)
    assert caught.value is error
    assert "redact" not in h.order()
    if role == "screen":
        assert "extract" not in h.order()


def test_valid_from_defaults_to_captured_at_and_explicit_dates_are_kept() -> None:
    h = _harness(
        screen=[CLEAR],
        extract=[
            {
                "items": [
                    _item("Hivewise deploys run on Tuesday."),
                    _item("Hivewise moved to Postgres 16.", valid_from="2026-09-01"),
                ]
            }
        ],
    )
    implicit, explicit = _run(_doc(P0), h).candidates

    assert implicit.core.valid_from == CAPTURED
    assert implicit.core.valid_from_explicit is False
    assert explicit.core.valid_from == datetime(2026, 9, 1, tzinfo=UTC)
    assert explicit.core.valid_from_explicit is True


@pytest.mark.parametrize(
    ("kind", "source_type"),
    [("memory", "memory"), ("session_facets", "session"), ("session_native", "session")],
)
def test_build_candidate_names_the_source_and_dedupes_flags(kind: str, source_type: str) -> None:
    extracted = ExtractedItem.model_validate(
        _item("Hivewise deploys run on Tuesday.", valid_from="2026-09-01", confidence=0.3)
    )
    item = build_candidate(
        extracted,
        doc=_doc(P0, kind=kind, project=None),
        scope=SCOPE,
        author=AUTHOR,
        flags=["low_confidence", "injection_suspect", "low_confidence"],
    )
    assert item.flags == ["injection_suspect", "low_confidence"]
    assert item.core.sources[0].type == source_type
    assert item.core.project is None
    assert item.core.valid_from.date() == date(2026, 9, 1)
    assert item.core.extraction_confidence == 0.3


def test_offline_roles_end_to_end_produce_one_candidate_per_chunk() -> None:
    offline = OfflineCompleter()
    budgets = {role: TokenBudget(role, None) for role in ("extract", "redact", "screen")}
    roles = Roles(extract=offline, redact=offline, screen=offline, budgets=budgets)
    result = run_document(
        _doc(P0, P1, P2), roles=roles, config=SMALL, scope=SCOPE, author=AUTHOR, now=NOW
    )

    assert [c.core.claim for c in result.candidates] == [
        "Deploys run on Tuesday.",
        "Call ops on [REDACTED:phone] or [REDACTED:email].",
        "Release notes live in the docs folder of the repository.",
    ]
    assert [c.flags for c in result.candidates] == [[], [], []]
    assert result.redaction_verified is True
    assert all(budget.spent > 0 for budget in budgets.values())


@pytest.mark.parametrize(
    "into_p2",
    [30, 33],  # the limit falls on the space before "folder", then inside "folder"
)
def test_cleaned_text_beyond_the_limit_is_truncated_and_logged(into_p2: int) -> None:
    text = " ".join([P0, P2, P1])  # one line, so the cut falls back to a whitespace
    limit = len(P0) + 1 + into_p2  # P0, its space, and the start of P2
    h = _harness(screen=[CLEAR], extract=[_items("A.")])
    logs: list[str] = []
    config = PipelineConfig(chunk_chars=500, max_document_chars=limit)
    result = _run(_doc(text), h, config, logs)

    assert result.truncated is True
    kept = len(P0) + 1 + 30  # up to the space before "folder"
    assert logs == [f"truncated {KEY} to {kept} characters"]  # the length kept, not the limit
    # Cut back to the last whitespace at or before the limit: no word is split.
    assert data_payload(h.prompts("extract")[0]) == REDACTED_P0 + " Release notes live in the docs"
    for prompt in h.prompts():
        for part in ("docs fo", "Call ops", "7946"):
            assert part not in prompt


def test_truncation_prefers_the_last_line_break_before_the_limit() -> None:
    doc = _doc(P0, P2, P1)
    limit = len(P0) + 2 + 30  # inside P2, after some of its spaces
    h = _harness(screen=[CLEAR], extract=[_items("A.")])
    logs: list[str] = []
    result = _run(doc, h, PipelineConfig(chunk_chars=500, max_document_chars=limit), logs)

    assert result.truncated is True
    assert logs == [f"truncated {KEY} to {len(P0) + 1} characters"]
    assert data_payload(h.prompts("extract")[0]) == REDACTED_P0
    assert all("Release notes" not in prompt for prompt in h.prompts())


def test_truncation_never_splits_a_secret_that_straddles_the_limit() -> None:
    tail = "Escalations go to dana.ops@example.net today."
    doc = _doc(P0 + " " + tail)
    limit = doc.text.index("@example.net")  # the @ falls exactly at the limit
    # A hard cut would leave a prefix that deterministic redaction does not recognise.
    assert "dana.ops" in pipeline.redact_text(doc.text[:limit]).text
    h = _harness(screen=[CLEAR], extract=[_items("A.")])
    logs: list[str] = []
    result = _run(doc, h, PipelineConfig(chunk_chars=500, max_document_chars=limit), logs)

    assert result.truncated is True
    assert logs == [f"truncated {KEY} to {doc.text.index(' dana')} characters"]
    [extract] = h.prompts("extract")
    assert data_payload(extract) == REDACTED_P0 + " Escalations go to"
    assert all("dana" not in prompt for prompt in h.prompts())


@pytest.mark.parametrize(
    "number", ["4111 1111 1111 1111", "GB82 WEST 1234 5698 7654 32", "+44 20 7946 0958"]
)
def test_truncation_never_splits_a_spaced_number(number: str) -> None:
    text = f"Pay the vendor at {number} by Friday."
    start = text.index(number)
    for into in range(1, len(number)):  # every place inside the number the limit can fall
        h = _harness(screen=[CLEAR], extract=[_items("A.")])
        config = PipelineConfig(chunk_chars=500, max_document_chars=start + into)
        _run(_doc(text), h, config)
        # The cut moves before the whole number: no group of it reaches a model.
        chunk_prompts = h.prompts("screen") + h.prompts("extract")
        assert [data_payload(prompt) for prompt in chunk_prompts] == ["Pay the vendor at"] * 2
        assert all("WEST" not in prompt and "7946" not in prompt for prompt in h.prompts())


def test_truncation_without_whitespace_cuts_hard_at_the_limit() -> None:
    token = "Tuesday;" * 20  # no whitespace at all, and not a base64 run
    h = _harness(screen=[CLEAR], extract=[_items("A.")])
    result = _run(_doc(token), h, PipelineConfig(chunk_chars=500, max_document_chars=50))

    assert result.truncated is True
    assert data_payload(h.prompts("extract")[0]) == token[:50]


def test_text_within_the_limit_once_cleaned_is_not_truncated() -> None:
    dump = "```\n" + "log line\n" * 40 + "```"  # a large fenced block: clean_text omits it
    doc = _doc(P0, dump)
    assert len(doc.text) > 300
    h = _harness(screen=[CLEAR], extract=[_items("A.")])
    logs: list[str] = []
    cleaned_length = len(P0) + 2 + len(OMITTED)  # at the limit exactly is not over it
    config = PipelineConfig(chunk_chars=500, max_document_chars=cleaned_length)
    result = _run(doc, h, config, logs)

    assert result.truncated is False
    assert logs == []
    assert data_payload(h.prompts("extract")[0]).endswith(OMITTED)
    assert all("log line" not in prompt for prompt in h.prompts())


def test_claims_that_are_only_masks_are_skipped_and_counted() -> None:
    chunk_0 = [
        _item("[REDACTED:email]"),
        _item("Hivewise deploys run on Tuesday."),
    ]
    chunk_1 = [
        _item("Dana Smith owns the staging database."),
        _item("Dana Smith"),
        _item(" [REDACTED:email] [REDACTED:phone]\n", excerpt="ops contact"),
    ]
    personal = "[REDACTED:personal]"
    masked = [
        chunk_0[0],
        chunk_0[1],
        _item(f"{personal} owns the staging database."),
        _item(personal),  # the model masked the whole claim
        chunk_1[2],
    ]
    h = _harness(
        screen=[{"flagged": True, "reason": "x"}, CLEAR],
        extract=[{"items": chunk_0}, {"items": chunk_1}],
        redact_role=FakeCompleter([{"items": masked}]),
    )
    result = _run(_doc(P0, P1), h)

    assert result.redaction_verified is True
    assert result.skipped_empty == 3
    assert [(c.core.claim, c.flags) for c in result.candidates] == [
        ("Hivewise deploys run on Tuesday.", ["injection_suspect"]),
        (f"{personal} owns the staging database.", []),
    ]


def test_blocklist_words_are_masked_before_any_model() -> None:
    h = _harness(screen=[CLEAR], extract=[_items("A project ships on Friday.")])
    result = _run(
        _doc("Project Zephyr ships on Friday."),
        h,
        PipelineConfig(chunk_chars=500, blocklist=["Zephyr"]),
    )

    assert result.redactions == {"blocklist": 1}
    assert all("Zephyr" not in prompt for prompt in h.prompts())
    assert "Project [REDACTED:blocklist] ships" in h.prompts("screen")[0]


def test_document_metadata_is_redacted_before_any_prompt_and_the_link_is_never_sent() -> None:
    # Deterministic before model applies to metadata too (R42).
    link = "file:///home/dev/zephyr/notes.md"
    doc = _doc(
        P0,
        link=link,
        project="https://ci-bot:tok3n@[git.example.com/zephyr/billing",  # a raw fallback
        participants=["dana@example.com", "Zephyr bot"],
    )
    h = _harness(screen=[CLEAR], extract=[_items("Hivewise deploys run on Tuesday.")])
    result = _run(doc, h, PipelineConfig(chunk_chars=500, blocklist=["Zephyr"]))

    for prompt in h.prompts():
        for hidden in ("zephyr", "tok3n", "dana", "/home/dev", "notes.md"):
            assert hidden not in prompt.lower()
    [extract] = h.prompts("extract")
    masked = (
        "https://ci-bot:[REDACTED:url-credentials]@[git.example.com/[REDACTED:blocklist]/billing"
    )
    assert f"Document key: {document_key(link)}" in extract.splitlines()
    assert f"Project: {masked}" in extract.splitlines()
    assert "Participants: [REDACTED:email], [REDACTED:blocklist] bot" in extract.splitlines()
    [candidate] = result.candidates
    assert candidate.core.project == masked  # the candidate keeps the redacted project
    assert candidate.core.sources[0].link == link  # the stored link is local data, unchanged


def test_a_metadata_value_whose_redaction_fails_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = pipeline.redact_text

    def failing(
        text: str, *, blocklist: Sequence[str] = (), names: Sequence[str] = ()
    ) -> Redaction:
        if text in ("acme/zephyr", "Dana Zephyr"):
            raise RedactionError("redaction failed: ValueError")
        return real(text, blocklist=blocklist, names=names)

    monkeypatch.setattr(pipeline, "redact_text", failing)
    doc = _doc(P0, project="acme/zephyr", participants=["Dana Zephyr", "assistant"])
    h = _harness(screen=[CLEAR], extract=[_items("Hivewise deploys run on Tuesday.")])
    result = _run(doc, h, PipelineConfig(chunk_chars=500))

    lines = h.prompts("extract")[0].splitlines()
    assert "Project: unknown" in lines and "Participants: assistant" in lines
    assert all("zephyr" not in prompt.lower() for prompt in h.prompts())
    assert result.candidates[0].core.project is None


def test_a_document_with_no_text_left_calls_no_model() -> None:
    h = _harness()
    result = _run(_doc("   ", "\t"), h)

    assert h.calls == []
    assert result.candidates == []
    assert result.redaction_verified is True
    assert result.redactions == {}


def test_defaults_and_role_budget_keys() -> None:
    config = PipelineConfig()
    assert (config.chunk_chars, config.low_confidence, config.blocklist) == (6000, 0.5, [])
    assert config.max_document_chars == 200_000

    offline = OfflineCompleter()
    with pytest.raises(ValueError, match="extract, redact, screen"):
        Roles(
            extract=offline,
            redact=offline,
            screen=offline,
            budgets={"extract": TokenBudget("extract", None)},
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"chunk_chars": 499},  # HarvestConfig's floor
        {"chunk_chars": 0},
        {"max_document_chars": 0},
        {"max_document_chars": -5},  # would cut from the end
        {"low_confidence": -0.1},
        {"low_confidence": 1.5},
    ],
)
def test_pipeline_config_refuses_out_of_range_values(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PipelineConfig(**bad)


def test_pipeline_config_accepts_its_bounds() -> None:
    config = PipelineConfig(chunk_chars=500, max_document_chars=1, low_confidence=0)
    assert (config.chunk_chars, config.max_document_chars, config.low_confidence) == (500, 1, 0)
    assert PipelineConfig(low_confidence=1).low_confidence == 1
