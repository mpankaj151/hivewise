"""`requeue_pre_team`: a member's pre-team local items go back to review under the member's
name, unapproved and unsigned, so the member's approval signs them and the push carries them
(decision 11); rulings, team-source items and non-member source types stay on this machine."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hivewise_core import review
from hivewise_core.config import build_classifier
from hivewise_core.disputes import open_or_join
from hivewise_core.errors import ConfigError
from hivewise_core.ingest import WriteOutcome, WriteResult
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ADD_HARVESTER_ID,
    KB_RULE_HARVESTER_ID,
    source_harvester_id,
)
from hivewise_core.keys import verify_core
from hivewise_core.records import Notice, NoticeKind, TombstoneKind, keyed_hash
from hivewise_core.schema import (
    LIVE_STATUSES,
    Approval,
    Author,
    Item,
    Kind,
    Scope,
    Source,
    Status,
    content_hash,
    new_item_id,
)
from hivewise_core.testing.factories import BOB, T0, make_item
from hivewise_core.testing.questions import make_question
from hivewise_harvester import team
from hivewise_harvester.cli import app
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.preteam import requeue_pre_team
from hivewise_harvester.push import queue_sink, queued
from hivewise_harvester.solo import Solo, open_solo, rewrite_solo_identity, set_team_server_url

runner = CliRunner()

PERSON = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
ADDED = ("Deploys happen on Tuesday.", "The release train leaves on Thursday.")
# `kb init`'s [solo] person, as a pre-team item names it.
PRE_TEAM = Author(person_id="solo", display_name="Me", harvester_id="kb-cli")


def _run(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _solo_install(directory: Path) -> list[str]:
    """`kb init` and two `kb add`s, while a solo install: the added items' ids."""
    _run("init", "--dir", str(directory))
    return [_run("add", claim, "--dir", str(directory)).split()[1] for claim in ADDED]


@pytest.fixture
def added(tmp_path: Path) -> list[str]:
    return _solo_install(tmp_path)


@pytest.fixture
def solo(tmp_path: Path, added: list[str]) -> Iterator[Solo]:
    """The solo install, then in team mode under a person id a team server minted."""
    set_team_server_url(tmp_path, "http://kb.test")
    rewrite_solo_identity(tmp_path, PERSON, "Alice")
    opened = open_solo(tmp_path)
    yield opened
    opened.store.close()


def _stored(solo: Solo, item_id: str) -> Item:
    item = solo.store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def _audits(solo: Solo) -> Counter[tuple[str, str | None]]:
    return Counter((e.action, e.item_id) for e in solo.store.query_audit())


def _local(scope: Scope, claim: str, *, source: str = "session", **core: object) -> Item:
    """A local live item by the pre-team `[solo]` person, approved by them."""
    return make_item(
        Status.ACTIVE,
        claim=claim,
        scope=scope,
        author=core.pop("author", PRE_TEAM),
        approval=Approval(approver="solo", approved_at=T0),
        sources=[Source(type=source, link="session://1", excerpt=claim, captured_at=T0)],
        **core,
    )


def test_local_live_items_go_back_to_review_under_the_members_name(
    solo: Solo, added: list[str]
) -> None:
    before = {item_id: _stored(solo, item_id) for item_id in added}
    for item in before.values():  # so the managed-field check below is not vacuous
        assert item.status in LIVE_STATUSES and item.core.approval is not None
        assert item.trust != 0.5 and item.ingested_at is not None
        assert item.core.scope == Scope.parse("person:solo")
    audits = _audits(solo)

    report = requeue_pre_team(solo)

    assert sorted(report.requeued) == sorted(added) and report.kept == 0
    for item_id, live in before.items():
        candidate = _stored(solo, item_id)
        assert candidate.status is Status.CANDIDATE
        assert candidate.core.approval is None and candidate.signature is None
        assert candidate.core.author == solo.author
        assert candidate.core.scope == Scope.parse(f"person:{solo.person_id}")
        assert (candidate.core.id, candidate.core.claim) == (live.core.id, live.core.claim)
        assert candidate.core.sources == live.core.sources
        assert candidate.core.valid_from == live.core.valid_from
        # What the server's push route takes (`_as_accepted`): managed fields at defaults.
        for name, field in Item.model_fields.items():
            if name in {"core", "flags", "status"}:
                continue
            assert getattr(candidate, name) == field.get_default(call_default_factory=True), name
    listed = solo.store.list_candidates(solo.reader.person_id)
    assert sorted(item.core.id for item in listed) == sorted(added)
    assert solo.store.tombstones_since(datetime(1970, 1, 1, tzinfo=UTC)) == []
    # Per item: its notices deleted (none here), its row deleted, its candidate put; and
    # graph_for's first write of the [solo] person now.
    written = _audits(solo) - audits
    actions = ("delete_notices_for", "delete_item", "put_candidate")
    assert written == Counter(
        {(action, item_id): 1 for item_id in added for action in actions}
        | {("put_person", None): 1}
    )


def test_a_team_scope_item_keeps_its_scope(solo: Solo) -> None:
    platform = Scope.parse("team:platform")
    third = _local(platform, "Builds run nightly.")
    solo.store.insert([third], actor="solo")

    report = requeue_pre_team(solo)

    assert third.core.id in report.requeued and report.kept == 0
    candidate = _stored(solo, third.core.id)
    assert candidate.status is Status.CANDIDATE and candidate.core.author == solo.author
    assert candidate.core.scope == platform


def test_rulings_and_foreign_source_types_stay(solo: Solo, added: list[str]) -> None:
    scope = Scope.parse("person:solo")
    ruling = _local(
        scope,
        "Rollbacks need a ticket.",
        source="ruling",
        author=Author(person_id="solo", display_name="Me", harvester_id=KB_RULE_HARVESTER_ID),
    )
    meeting = _local(scope, "The cache TTL is 60 seconds.", source="meeting")
    superseded = _local(scope, "Builds run weekly.").model_copy(
        update={"status": Status.SUPERSEDED}
    )
    question = make_question("When is the freeze?", status=Status.ACTIVE)
    assert question.core.kind is Kind.OPEN_QUESTION
    others = [ruling, meeting, superseded, question]
    solo.store.insert(others, actor="solo")
    held = {item.core.id: _stored(solo, item.core.id) for item in others}

    report = requeue_pre_team(solo)

    assert sorted(report.requeued) == sorted(added) and report.kept == 2
    for item_id, item in held.items():
        assert _stored(solo, item_id) == item


def test_kb_add_team_source_and_other_peoples_items_stay(solo: Solo, added: list[str]) -> None:
    scope = Scope.parse("person:solo")
    platform = Scope.parse("team:platform")
    kb_add = _local(
        scope,
        "Rollbacks need a ticket.",
        source="manual",
        author=Author(person_id="solo", display_name="Me", harvester_id=KB_ADD_HARVESTER_ID),
    )
    from_source = _local(
        scope,
        "The cache TTL is 60 seconds.",
        author=Author(person_id="solo", display_name="Me", harvester_id=source_harvester_id("n")),
    )
    bobs = _local(platform, "Builds run nightly.", author=BOB)  # ruling M5b-R10-1
    others = [kb_add, from_source, bobs]
    solo.store.insert(others, actor="solo")
    held = {item.core.id: _stored(solo, item.core.id) for item in others}

    report = requeue_pre_team(solo)

    assert sorted(report.requeued) == sorted(added) and report.kept == 3
    for item_id, item in held.items():
        assert _stored(solo, item_id) == item


def test_a_requeued_item_leaves_its_dispute_and_its_notices_go(
    solo: Solo, added: list[str]
) -> None:
    scope = Scope.parse("person:solo")
    a = _stored(solo, added[0])
    b = _local(scope, "Deploys happen on Wednesday.", source="meeting")  # it stays
    solo.store.insert([b], actor="solo")
    context = team.ingest_context(solo, build_classifier(solo.config))
    with solo.store.batch():
        dispute = open_or_join(solo.store, a, b, context=context, actor="solo")
    notice = Notice(
        id=new_item_id(),
        recipient=solo.person_id,
        kind=NoticeKind.CONTESTED,
        item_id=a.core.id,
        source_link=None,
        captured_at=None,
        created_at=T0,
    )
    solo.store.put_notice(notice, actor="solo")
    assert {_stored(solo, i).status for i in (a.core.id, b.core.id)} == {Status.DISPUTED}

    report = requeue_pre_team(solo)

    assert a.core.id in report.requeued and report.kept == 1
    closed = solo.store.get_dispute(dispute.id)
    assert closed is not None and closed.closed_at is not None
    assert closed.item_ids == [b.core.id]
    assert solo.store.list_disputes(item_id=a.core.id, open_only=True) == []
    assert _stored(solo, b.core.id).status is Status.ACTIVE  # no votes: back to active
    assert solo.store.get_notice(notice.id) is None
    assert _stored(solo, a.core.id).status is Status.CANDIDATE


def test_a_claim_a_local_tombstone_blocks_stays(solo: Solo, added: list[str]) -> None:
    stored, rewritten = (_stored(solo, item_id) for item_id in added)
    secret = solo.store.get_meta().secret
    member = Scope.parse(f"person:{solo.person_id}")
    for stone in (
        keyed_hash(secret, stored.content_hash, None),  # as stored, in person:solo
        keyed_hash(secret, content_hash(rewritten.core.claim, member), None),  # as rewritten
    ):
        solo.store.put_tombstone(new_item_id(), stone, TombstoneKind.FORGET)

    report = requeue_pre_team(solo)

    assert (report.requeued, report.kept) == ([], 2)
    assert [_stored(solo, item_id) for item_id in added] == [stored, rewritten]


def test_it_refuses_outside_team_mode(tmp_path: Path) -> None:
    ids = _solo_install(tmp_path)
    solo = open_solo(tmp_path)
    try:
        with pytest.raises(ConfigError, match=r"^kb import --pre-team needs \[team\] server_url"):
            requeue_pre_team(solo)
        assert all(_stored(solo, item_id).status is Status.ACTIVE for item_id in ids)
    finally:
        solo.store.close()


def test_a_requeued_item_can_be_accepted_and_queued_for_push(solo: Solo, added: list[str]) -> None:
    requeue_pre_team(solo)
    signer = ensure_device_key(solo)
    _, record = signer

    report = review.accept(
        solo.store,
        added,
        reviewer=solo.reader.person_id,
        approver=solo.person_id,
        actor=solo.person_id,
        include_flagged=False,
        context=team.ingest_context(solo, build_classifier(solo.config)),
        signer=signer,
        sink=queue_sink(solo, record.key_id),
    )

    assert sorted(report.written, key=lambda r: r.id) == [
        WriteResult(id=item_id, outcome=WriteOutcome.QUEUED) for item_id in sorted(added)
    ]
    items = [item for batch in queued(solo) for item in batch.items]
    assert sorted(item.core.id for item in items) == sorted(added)
    for item in items:  # the push route's binding: approver and author are the key's person
        assert record.person_id == solo.person_id == PERSON
        assert item.signature is not None and item.signer_key_id == record.key_id
        assert verify_core(item.core, item.signature, record.public_key)
        assert item.core.approval is not None and item.core.approval.approver == solo.person_id
        assert item.core.author.person_id == solo.person_id
