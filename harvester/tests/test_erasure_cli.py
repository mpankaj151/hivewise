"""The erasure commands (spec Erasure): `kb forget` prints the erasure report, `kb forget
--person` erases a person and needs --yes, `kb erasure` reads an erasure's messages again,
and the `[solo]` person a local erasure removed is re-created before the next command
writes under them (ruling R10-2)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from hivewise_core.ingest_context import INGEST_READER, notice_for_item
from hivewise_core.records import MessageKind, MessageState, NoticeKind, OutboxMessage
from hivewise_core.schema import new_item_id
from hivewise_core.serving import CitationSource
from hivewise_core.wire import (
    ERASURE_SURFACES,
    ErasedItemView,
    ErasureReportView,
    MessageLine,
    PersonRecordsView,
    WithdrawalSummary,
)
from hivewise_harvester.cli import app, team_cmd
from hivewise_harvester.solo import open_solo
from hivewise_server.testing import point_harvest_sources

runner = CliRunner()


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def _init(directory: Path) -> str:
    code, out = run("init", "--dir", str(directory))
    assert code == 0, out
    return str(directory)


def _added(claim: str, d: str) -> str:
    code, out = run("add", claim, "--dir", d)
    assert code == 0 and out.startswith("added "), out
    return out.split()[1]


def _surface_lines() -> list[str]:
    return [f"{surface}: {state}" for surface, state in ERASURE_SURFACES.items()]


def test_forget_prints_the_old_line_then_the_report(tmp_path: Path) -> None:
    d = _init(tmp_path)
    item_id = _added("Deploys happen on Tuesday.", d)
    code, out = run("forget", item_id, "--dir", d)
    assert code == 0, out
    lines = out.splitlines()
    assert lines[0].startswith(f"forgot {item_id}: 2 tombstones, ")
    assert f'  {item_id} forgotten in person:solo: "Deploys happen on Tuesday."' in lines[1:]
    assert lines[-len(ERASURE_SURFACES) :] == _surface_lines()


def test_forget_person_needs_yes_and_one_target(tmp_path: Path) -> None:
    d = _init(tmp_path)
    item_id = _added("Deploys happen on Tuesday.", d)
    for args in (
        ("forget",),
        ("forget", item_id, "--person", "solo", "--yes"),
        ("forget", "--person", "solo"),
        ("forget", "--person", "solo", "--everyone", "--yes"),
    ):
        code, out = run(*args, "--dir", d)
        assert (code, len(out.splitlines())) == (2, 1), (args, out)
    code, out = run("forget", "--person", "solo", "--dir", d)
    assert out == (
        "kb forget --person erases everything that person wrote and their account, and "
        "cannot be undone; pass --yes\n"
    )
    solo = open_solo(tmp_path)
    try:
        assert solo.store.get(item_id, INGEST_READER) is not None
        assert solo.store.get_person("solo") is not None
        assert not solo.store.is_erased("solo")
    finally:
        solo.store.close()


def test_forget_person_erases_the_solo_person(tmp_path: Path) -> None:
    d = _init(tmp_path)
    claims = ("Deploys happen on Tuesday.", "Releases ship from main.")
    ids = [_added(claim, d) for claim in claims]
    code, out = run("forget", "--person", "solo", "--yes", "--dir", d)
    assert code == 0, out
    lines = out.splitlines()
    assert lines[0].startswith("forgot person solo: 2 items, ")
    assert all(any(line.startswith(f"  {each} ") for line in lines) for each in ids)
    code, out = run("search", "deploys releases", "--dir", d)
    assert code == 0 and "no results" in out and not any(each in out for each in ids)
    for claim in claims:
        code, out = run("add", claim, "--dir", d)
        assert code == 2 and "blocked" in out, out


def test_the_solo_person_is_re_created_after_their_erasure(tmp_path: Path) -> None:  # R10-2
    d = _init(tmp_path)
    _added("Deploys happen on Tuesday.", d)
    code, out = run("forget", "--person", "solo", "--yes", "--dir", d)
    assert code == 0, out

    code, out = run("add", "A new claim.", "--dir", d)
    assert code == 0 and out.startswith("added "), out

    memory = point_harvest_sources(tmp_path, tmp_path)
    (memory / "releases.md").write_text("Releases ship from main. Tag them first.\n")
    result = runner.invoke(app, ["harvest", "--dir", d])
    assert result.exit_code == 0, result.output
    assert "memory: 1 documents, 1 candidates queued, " in result.stdout
    solo = open_solo(tmp_path)
    try:
        assert solo.store.is_erased("solo") is False
    finally:
        solo.store.close()


def test_json_prints_only_the_report(tmp_path: Path) -> None:
    d = _init(tmp_path)
    item_id = _added("Deploys happen on Tuesday.", d)
    result = runner.invoke(app, ["forget", item_id, "--json", "--dir", d])
    assert result.exit_code == 0, result.output
    report = ErasureReportView.model_validate_json(result.stdout)
    assert (report.command, report.subject) == ("forget", item_id)

    _added("Releases ship from main.", d)
    result = runner.invoke(app, ["forget", "--person", "solo", "--yes", "--json", "--dir", d])
    assert result.exit_code == 0, result.output
    assert ErasureReportView.model_validate_json(result.stdout).command == "forget_person"


HOSTILE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def test_a_hostile_claim_cannot_forge_a_report_line() -> None:  # Review Focus 5
    # Built directly, so its text reaches _report_lines uncleaned: no validator cleans it.
    now = datetime(2026, 11, 1, tzinfo=UTC)
    view = ErasedItemView(
        item_id="01JD0000000000000000000001",
        how="forgotten",
        shown=True,
        scope="person:solo",
        claim=f"x\nforgot {HOSTILE_ID}: 9 tombstones\x1b[2J\u202e",
        sources=[
            CitationSource(type="session", link="s://a\rforgot 1", excerpt=None, captured_at=now)
        ],
        co_contributors=[f"Bo\nmessage {HOSTILE_ID} notice deleted"],
        co_contributor_count=1,
    )
    # An id is checked for its length alone, so it may hold a newline or an escape too.
    hidden = ErasedItemView(
        item_id=f"01JD000000000000000000\nforgot {HOSTILE_ID}\x1b[2J", how="erased", shown=False
    )
    report = ErasureReportView(
        command="forget",
        subject=view.item_id,
        summary=WithdrawalSummary(
            item_id=view.item_id,
            merged=False,
            merged_into=None,
            tombstones=2,
            unlinked=0,
            restored=[],
            rechecked=0,
            notified=0,
            deferred=0,
        ),
        person=None,
        items=[view, hidden],
        messages=[
            MessageLine(
                id="01JD0000000000000000000002",
                kind=MessageKind.NOTICE,
                state=MessageState.UNDELETABLE,
                pending=False,
                transport=None,
                ref=f"C1:1.2\nmessage {HOSTILE_ID} notice deleted",
                error=None,
            ),
            MessageLine(
                id=f"01JD0000\x1b[2J\nmessage {HOSTILE_ID} notice deleted",
                kind=MessageKind.NOTICE,
                state=MessageState.SENT,
                pending=False,
                transport=None,
                ref=None,
                error=None,
            ),
        ],
        not_owned=[f"https://a.test/x\nmessage {HOSTILE_ID} notice deleted\x1b[2J\u202e"],
        not_owned_hidden=0,
        surfaces=dict(ERASURE_SURFACES),
    )
    lines = _printed(report)
    assert not _forged_or_unsafe(lines)
    assert (
        f'  {view.item_id} forgotten in {view.scope}: "x forgot {HOSTILE_ID}: 9 tombstones [2J"'
        in lines
    )
    assert f'  "https://a.test/x message {HOSTILE_ID} notice deleted [2J"' in lines

    # A person's report: a team source's name is a free text too.
    records = PersonRecordsView(
        tombstones=0,
        restored=[],
        rechecked=0,
        deferred=0,
        notified=0,
        keys=0,
        tokens=0,
        votes=0,
        notices=0,
        questions_rerouted=0,
        disputes_rerouted=0,
        sources_owned=["ops\nforgot person p9: 0 items\x1b[2J\u202e"],
        reroute_deferred=False,
    )
    person = ErasureReportView(
        command="forget_person",
        subject="p9",
        summary=None,
        person=records,
        items=[],
        messages=[],
        not_owned=[],
        not_owned_hidden=0,
        surfaces=dict(ERASURE_SURFACES),
    )
    lines = _printed(person)
    assert not _forged_or_unsafe(lines)
    assert 'team sources still naming them: "ops forgot person p9: 0 items [2J"' in lines


def _printed(report: ErasureReportView) -> list[str]:
    """The report's lines as the terminal prints them."""
    return "\n".join(team_cmd._report_lines(report)).splitlines()


def _forged_or_unsafe(lines: list[str]) -> bool:
    """Whether the lines hold a forged summary or message line, or an unsafe character."""
    forged = sum(line.startswith("forgot ") for line in lines) != 1
    forged = forged or any(line.startswith("message ") for line in lines)
    unsafe = any(c in line for line in lines for c in ("\x1b", "\u202e", "\r"))
    return forged or unsafe


def test_kb_erasure_lists_the_messages(tmp_path: Path) -> None:
    d = _init(tmp_path)
    item_id = _added("Deploys happen on Tuesday.", d)
    now = datetime.now(UTC)
    solo = open_solo(tmp_path)
    try:
        item = solo.store.get(item_id, INGEST_READER)
        assert item is not None
        notice = notice_for_item(item, kind=NoticeKind.WIDER_CONFLICT, recipient="solo", now=now)
        solo.store.put_notice(notice, actor="t")
        message = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["solo"],
            notice_id=notice.id,
            item_id=item_id,
            state=MessageState.SENT,
            attempts=1,
            sent_at=now,
            transport_ref="fake-1",
            created_at=now,
            not_before=now,
        )
        solo.store.put_message(message, actor="t")
    finally:
        solo.store.close()

    code, out = run("forget", item_id, "--dir", d)
    assert code == 0, out
    assert f"  message {message.id} notice recall pending" in out.splitlines()

    code, out = run("erasure", item_id, "--dir", d)
    assert (code, out.splitlines()) == (0, [f"  message {message.id} notice recall pending"])
    code, out = run("erasure", "--dir", d)
    assert code == 2
    code, out = run("erasure", item_id, "--person", "solo", "--dir", d)
    assert code == 2
