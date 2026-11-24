"""The member's persistent push queue: batches written beside kb.toml, the team-mode accept sink
that fills it, and push_all, which sends each batch, signed as a whole, to the team server."""

import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from ulid import ULID

from hivewise_core import review
from hivewise_core.config import CONFIG_FILENAME, build_classifier, default_config_toml
from hivewise_core.errors import StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ADD_HARVESTER_ID,
    KB_ASK_HARVESTER_ID,
    is_kb_ask,
)
from hivewise_core.keys import generate_private_key, public_key_text, verify_core, verify_payload
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import KeyRecord
from hivewise_core.schema import ITEM_ID_PATTERN, Approval, Author, Item, Source, Status
from hivewise_core.testing.factories import T0, make_item, make_key
from hivewise_core.testing.questions import make_question
from hivewise_core.wire import ErasureReportView
from hivewise_harvester import push as push_module
from hivewise_harvester import team
from hivewise_harvester.cli import _erase_this_machine
from hivewise_harvester.harvest import load_status, save_status
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.push import (
    Dropped,
    PushBatch,
    drop_copies,
    drop_tombstoned,
    enqueue,
    push_all,
    queue_sink,
    queued,
    rejected_ids,
    team_mode,
)
from hivewise_harvester.solo import PUSH_QUEUE_DIR, Solo, open_solo

_TEAM_LINE = '# server_url = "https://kb.example.com"  # set to push to a team server'
_NOW = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

Answer = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def solo(tmp_path: Path) -> Iterator[Solo]:
    """`kb init`'s kb.toml with `[team] server_url = "http://kb.test"`, its store open."""
    text = default_config_toml()
    assert _TEAM_LINE in text
    (tmp_path / CONFIG_FILENAME).write_text(
        text.replace(_TEAM_LINE, 'server_url = "http://kb.test"')
    )
    opened = open_solo(tmp_path)
    yield opened
    opened.store.close()


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _approved(solo: Solo, claim: str) -> Item:
    """An approved candidate of the `[solo]` person's, as accept hands it on; never stored."""
    item = make_item(Status.CANDIDATE, claim=claim, author=solo.author, scope=solo.scope)
    core = item.core.model_copy(
        update={"approval": Approval(approver=solo.person_id, approved_at=T0)}
    )
    return item.model_copy(update={"core": core})


def _candidate(solo: Solo, claim: str, *, author: Author | None = None) -> Item:
    """One unapproved candidate in the `[solo]` person's queue, from one notes file."""
    item = make_item(
        Status.CANDIDATE,
        claim=claim,
        author=author or solo.author,
        scope=solo.scope,
        sources=[
            Source(type="memory", link="file:///notes/deploys.md", excerpt=claim, captured_at=T0)
        ],
    )
    solo.store.put_candidate(item)
    return item


def _accept(solo: Solo, ids: Sequence[str], signer: tuple[Any, KeyRecord]) -> review.AcceptReport:
    """kb review accept in team mode: approved and signed with `signer`, into the queue."""
    return review.accept(
        solo.store,
        ids,
        reviewer=solo.reader.person_id,
        approver=solo.person_id,
        actor=solo.person_id,
        include_flagged=False,
        context=team.ingest_context(solo, build_classifier(solo.config)),
        signer=signer,
        sink=queue_sink(solo, signer[1].key_id),
    )


def _client(answers: list[Answer]) -> tuple[httpx.Client, list[httpx.Request]]:
    """A client whose every request is answered by the next of `answers`: the requests."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answers.pop(0)(request)

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def _results(*results: dict[str, Any]) -> Answer:
    return lambda request: httpx.Response(200, json={"results": list(results)})


def _status(code: int, body: Any = None) -> Answer:
    return lambda request: httpx.Response(code, json=body)


def _body(request: httpx.Request) -> dict[str, Any]:
    body = json.loads(request.content)
    assert isinstance(body, dict)
    return body


def _signed_by(request: httpx.Request, public_key: str) -> bool:
    """Whether the posted body's signature verifies, over the body less the signature."""
    body = _body(request)
    signature = body.pop("signature")
    return verify_payload(body, signature, public_key)


def _ids(request: httpx.Request) -> list[str]:
    return [item["core"]["id"] for item in _body(request)["items"]]


def test_enqueue_writes_one_private_batch_file_and_queued_reads_them_in_order(
    solo: Solo,
) -> None:
    folder = solo.directory / PUSH_QUEUE_DIR
    assert team_mode(solo) and queued(solo) == [] and not folder.exists()
    two = [_approved(solo, "Deploys happen on Tuesday."), _approved(solo, "Builds run nightly.")]
    first = enqueue(solo, two, key_id="0" * 16)
    later = [
        enqueue(solo, [_approved(solo, f"Rule {n} holds.")], key_id="1" * 16) for n in range(20)
    ]
    batches = [first, *later]
    assert _mode(folder) == 0o700
    files = sorted(path.name for path in folder.iterdir())
    assert files == [f"{batch.id}.json" for batch in batches]  # one file per call
    for batch in batches:
        path = folder / f"{batch.id}.json"
        assert _mode(path) == 0o600
        assert PushBatch.model_validate_json(path.read_bytes()) == batch
        assert re.fullmatch(ITEM_ID_PATTERN, batch.id) and batch.created_at.tzinfo is not None
    assert (first.key_id, first.items) == ("0" * 16, two)
    assert [batch.key_id for batch in later] == ["1" * 16] * 20
    assert queued(solo) == batches
    # Only the top level is the queue: a refused batch and a temporary file are not in it.
    (folder / "refused").mkdir()
    (folder / f"{first.id}.json").rename(folder / "refused" / f"{first.id}.json")
    (folder / f".{later[0].id}.json.tmp").write_text("partial")
    assert queued(solo) == later
    # A batch queued after one whose id is later still sorts after it, so the queue keeps its
    # order within one millisecond, or across a clock that stepped back.
    ahead = later[-1].model_copy(
        update={"id": str(ULID.from_datetime(datetime(2099, 1, 1, tzinfo=UTC)))}
    )
    (folder / f"{ahead.id}.json").write_text(ahead.model_dump_json())
    after = enqueue(solo, [_approved(solo, "Rollbacks need a ticket.")], key_id="1" * 16)
    assert after.id > ahead.id and queued(solo) == [*later, ahead, after]


def test_queue_sink_queues_signed_items_and_discards_their_candidates(solo: Solo) -> None:
    signer = ensure_device_key(solo)
    _, record = signer
    one = _candidate(solo, "Deploys happen on Tuesday.")
    two = _candidate(solo, "Deploys need a green build.")
    report = _accept(solo, [one.core.sources[0].link], signer)  # their one document
    ids = sorted([one.core.id, two.core.id])
    assert report.written == [WriteResult(id=i, outcome=WriteOutcome.QUEUED) for i in ids]
    [batch] = queued(solo)
    assert batch.key_id == record.key_id and [item.core.id for item in batch.items] == ids
    for item in batch.items:
        assert item.signature is not None and item.signer_key_id == record.key_id
        assert item.core.approval is not None and item.core.approval.approver == solo.person_id
        assert verify_core(item.core, item.signature, record.public_key)
    # The batch file is the durable copy now: no candidate row, and nothing written here.
    assert solo.store.list_candidates(solo.reader.person_id) == []
    assert solo.store.counts_by_status() == {}
    discards = [e for e in solo.store.query_audit() if e.action == "discard_candidate"]
    assert sorted((e.item_id, e.actor) for e in discards) == [(i, solo.person_id) for i in ids]
    assert _mode(solo.directory / PUSH_QUEUE_DIR / f"{batch.id}.json") == 0o600


def test_queue_sink_splits_a_long_documents_items_into_batches_of_at_most_the_limit(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two a batch here, so five candidates from one document fill three batch files; the
    # real limit, 200, keeps every batch a fifth of what the server's MAX_PUSH_ITEMS takes.
    monkeypatch.setattr(push_module, "PUSH_BATCH_ITEMS", 2)
    signer = ensure_device_key(solo)
    candidates = [_candidate(solo, f"Deploys need {n} approvals.") for n in range(5)]
    report = _accept(solo, [candidates[0].core.sources[0].link], signer)  # their one document
    ids = sorted(item.core.id for item in candidates)
    assert report.written == [WriteResult(id=i, outcome=WriteOutcome.QUEUED) for i in ids]
    batches = queued(solo)
    assert [len(batch.items) for batch in batches] == [2, 2, 1]
    assert [item.core.id for batch in batches for item in batch.items] == ids  # in order, once
    assert solo.store.list_candidates(solo.reader.person_id) == []


def test_queue_sink_leaves_a_kb_add_candidate_in_place(solo: Solo) -> None:
    signer = ensure_device_key(solo)
    marker = Author(person_id=solo.person_id, display_name="Me", harvester_id=KB_ADD_HARVESTER_ID)
    added = _candidate(solo, "Deploys happen on Tuesday.", author=marker)
    report = _accept(solo, [added.core.id], signer)
    assert report.written == [
        WriteResult(id=added.core.id, outcome=WriteOutcome.REJECTED, reason="kb_add_server_side")
    ]
    assert queued(solo) == [] and not (solo.directory / PUSH_QUEUE_DIR).exists()
    [kept] = solo.store.list_candidates(solo.reader.person_id)
    assert kept.core.id == added.core.id and kept.signature is None
    assert "discard_candidate" not in [e.action for e in solo.store.query_audit()]


def test_queue_sink_leaves_a_question_in_place(solo: Solo) -> None:
    # A second guard behind accept's split: a question handed to the sink is never pushed.
    _, record = ensure_device_key(solo)
    flagged = make_question(
        asker=solo.author, scope=solo.scope, approved=False, flags=[INJECTION_SUSPECT]
    )
    solo.store.put_candidate(flagged)
    approved = solo.store.approve(flagged.core.id, solo.person_id)
    results = queue_sink(solo, record.key_id)([approved])
    assert results == [
        WriteResult(id=flagged.core.id, outcome=WriteOutcome.REJECTED, reason="kb_ask_not_pushed")
    ]
    assert queued(solo) == [] and not (solo.directory / PUSH_QUEUE_DIR).exists()
    [kept] = solo.store.list_candidates(solo.reader.person_id)
    assert kept.core.id == flagged.core.id
    assert "discard_candidate" not in [e.action for e in solo.store.query_audit()]


def test_queue_sink_leaves_a_legacy_kb_ask_candidate_in_place(solo: Solo) -> None:
    # A fact harvested under the kb-ask id before M4a reserved it is no question, so accept
    # hands it to the sink: the sink refuses it by name, whatever its kind, and keeps its row.
    signer = ensure_device_key(solo)
    marker = Author(person_id=solo.person_id, display_name="Me", harvester_id=KB_ASK_HARVESTER_ID)
    legacy = _candidate(solo, "Deploys happen on Tuesday.", author=marker)
    assert not is_kb_ask(legacy)
    report = _accept(solo, [legacy.core.id], signer)
    assert report.written == [
        WriteResult(id=legacy.core.id, outcome=WriteOutcome.REJECTED, reason="kb_ask_not_pushed")
    ]
    assert queued(solo) == [] and not (solo.directory / PUSH_QUEUE_DIR).exists()
    [kept] = solo.store.list_candidates(solo.reader.person_id)
    assert kept.core.id == legacy.core.id
    assert "discard_candidate" not in [e.action for e in solo.store.query_audit()]

    # The positive control: an ordinary candidate beside it is still queued.
    pushed = _candidate(solo, "Builds run nightly.")
    report = _accept(solo, [pushed.core.id], signer)
    assert report.written == [WriteResult(id=pushed.core.id, outcome=WriteOutcome.QUEUED)]
    assert [item.core.id for batch in queued(solo) for item in batch.items] == [pushed.core.id]


def test_push_all_sends_oldest_first_deletes_on_200_and_keeps_the_batch_on_failure(
    solo: Solo,
) -> None:
    key, record = ensure_device_key(solo)
    a1, a2 = _approved(solo, "Deploys happen on Tuesday."), _approved(solo, "Builds run nightly.")
    first = enqueue(solo, [a1, a2], key_id=record.key_id)
    second = enqueue(solo, [_approved(solo, "Releases are tagged.")], key_id=record.key_id)
    client, requests = _client(
        [
            _results(
                {"id": a1.core.id, "outcome": "written"},
                {"id": a2.core.id, "outcome": "rejected", "reason": "approver_cannot_read_scope"},
            ),
            _status(503, {"error": "BudgetExhausted"}),
        ]
    )
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.written, report.left, report.error) == (1, 1, 1, "HTTP 503")
    assert report.rejected == {"approver_cannot_read_scope": 1}
    # Oldest first, each to the server's push route, signed as a whole by the device key.
    assert [str(r.url) for r in requests] == ["http://kb.test/v1/push"] * 2
    assert [_ids(r) for r in requests] == [[a1.core.id, a2.core.id], [second.items[0].core.id]]
    body = _body(requests[0])
    assert (body["key_id"], body["sent_at"]) == (record.key_id, _NOW.isoformat())
    assert set(body) == {"key_id", "sent_at", "items", "signature"}
    assert "content_hash" not in body["items"][0]
    assert all(_signed_by(r, record.public_key) for r in requests)
    assert "PRIVATE" not in requests[0].content.decode()
    assert queued(solo) == [second]  # the 200 deleted the first; the 503 kept the second
    assert load_status(solo.directory).server_rejections == {"approver_cannot_read_scope": 1}
    assert first.id not in [path.stem for path in (solo.directory / PUSH_QUEUE_DIR).iterdir()]

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client, requests = _client([unreachable])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.left, report.error) == (0, 1, "ConnectError")
    assert queued(solo) == [second]

    # A 400 refuses the batch for good: it moves to push-queue/refused/ and the loop goes on.
    third = enqueue(solo, [_approved(solo, "Hotfixes skip the queue.")], key_id=record.key_id)
    blocked = {"id": third.items[0].core.id, "outcome": "blocked", "reason": "tombstone"}
    client, requests = _client([_status(400, {"error": "ValidationError"}), _results(blocked)])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.refused, report.left, report.error) == (1, 1, 0, None)
    assert (report.blocked, report.rejected) == (1, {})  # a block is counted once, as blocked
    refused = solo.directory / PUSH_QUEUE_DIR / "refused" / f"{second.id}.json"
    assert PushBatch.model_validate_json(refused.read_bytes()) == second
    assert _mode(refused.parent) == 0o700
    assert queued(solo) == [] and len(requests) == 2
    assert load_status(solo.directory).server_rejections == {
        "approver_cannot_read_scope": 1,
        "tombstone": 1,
    }

    # A 401 keeps the batch, records its code, and stops the loop: no later batch is sent.
    fourth = enqueue(solo, [_approved(solo, "Rollbacks need a ticket.")], key_id=record.key_id)
    fifth = enqueue(solo, [_approved(solo, "Canaries run first.")], key_id=record.key_id)
    for answer, code in (
        (_status(401, {"error": "revoked_key"}), "revoked_key"),
        (_status(401, {"error": "who knows"}), "unauthorised"),
        (lambda request: httpx.Response(401, text="no"), "unauthorised"),
    ):
        client, requests = _client([answer])
        report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
        assert (report.sent_batches, report.left, report.error) == (0, 2, f"HTTP 401 {code}")
        assert report.rejected == {code: 1} and len(requests) == 1
        assert _ids(requests[0]) == [fourth.items[0].core.id]
    assert queued(solo) == [fourth, fifth]
    rejections = load_status(solo.directory).server_rejections
    assert (rejections["revoked_key"], rejections["unauthorised"]) == (1, 2)

    # A batch queued under key A and pushed after a rotation to key B is signed by B and names
    # B: the key at enqueue time stays in the file for the record only.
    rotated = generate_private_key()
    b = make_key(solo.person_id, public_key=public_key_text(rotated))
    client, requests = _client(
        [
            _results({"id": fourth.items[0].core.id, "outcome": "noop"}),
            _results({"id": fifth.items[0].core.id, "outcome": "merged", "target_id": "X" * 26}),
        ]
    )
    report = push_all(solo, key=rotated, key_id=b.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.noop, report.merged, report.left) == (2, 1, 1, 0)
    assert [_body(r)["key_id"] for r in requests] == [b.key_id] * 2
    assert all(_signed_by(r, b.public_key) for r in requests)
    assert not any(_signed_by(r, record.public_key) for r in requests)
    assert fourth.key_id == record.key_id and queued(solo) == []


def test_push_all_returns_revoked_key_items_unapproved_and_keeps_the_batch_until_stored(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, record = ensure_device_key(solo)
    kept, revoked = (
        _approved(solo, "Deploys happen on Tuesday."),
        _approved(solo, "Builds nightly."),
    )
    signed = [
        item.model_copy(update={"signature": "sig", "signer_key_id": "2" * 16})
        for item in (kept, revoked)
    ]
    batch = enqueue(solo, signed, key_id=record.key_id)
    answer = _results(
        {"id": kept.core.id, "outcome": "written"},
        {"id": revoked.core.id, "outcome": "rejected", "reason": "revoked_key"},
    )

    # A put_candidate that fails keeps the batch, names the error type and stops the loop.
    def failing(item: Item) -> None:
        raise StoreError("disk full")

    monkeypatch.setattr(solo.store, "put_candidate", failing)
    client, _ = _client([answer])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.returned, report.left, report.error) == (
        0,
        0,
        1,
        "StoreError",
    )
    assert queued(solo) == [batch]
    # Nothing of the batch is counted until it is handled, so its resend counts it once.
    assert load_status(solo.directory).server_rejections == {}
    monkeypatch.undo()

    client, _ = _client([answer])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.written, report.returned, report.left) == (1, 1, 1, 0)
    assert report.rejected == {"revoked_key": 1} and queued(solo) == []
    # It is back in the local queue unapproved and unsigned, for a person to approve again.
    [back] = solo.store.list_candidates(solo.reader.person_id)
    assert back.core.id == revoked.core.id and back.core.claim == revoked.core.claim
    assert (back.core.approval, back.signature, back.signer_key_id) == (None, None, None)
    status = load_status(solo.directory)
    assert status.returned_for_review == [revoked.core.id]
    assert status.server_rejections == {"revoked_key": 1}

    # A resend after a crash finds it already held: it is neither put nor returned again.
    enqueue(solo, [signed[1]], key_id=record.key_id)
    client, _ = _client(
        [_results({"id": revoked.core.id, "outcome": "rejected", "reason": "revoked_key"})]
    )
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.returned, report.left) == (1, 0, 0)
    assert queued(solo) == [] and len(solo.store.list_candidates(solo.reader.person_id)) == 1
    assert load_status(solo.directory).returned_for_review == [revoked.core.id]
    stored = solo.store.get(revoked.core.id, INGEST_READER)
    assert stored is not None and stored.core.approval is None

    # Once it is approved again its id leaves the list on the next save.
    solo.store.approve(revoked.core.id, solo.person_id)
    blocked = enqueue(solo, [_approved(solo, "Releases are tagged.")], key_id=record.key_id)
    client, _ = _client(
        [_results({"id": blocked.items[0].core.id, "outcome": "blocked", "reason": "tombstone"})]
    )
    push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert load_status(solo.directory).returned_for_review == []


def test_push_all_returns_what_the_server_may_take_later_and_keeps_the_rest(
    solo: Solo,
) -> None:
    key, record = ensure_device_key(solo)
    claims = {
        "written": "Deploys happen on Tuesday.",
        "approver_cannot_read_scope": "Builds run nightly.",  # until an admin adds the team
        "author_name_not_key_person": "Releases are tagged.",  # until a rename resolves
        "revoked_key": "Canaries run first.",
        "managed_fields": "Hotfixes skip the queue.",  # never valid here: kept aside
        "ruling_source": "Rollbacks need a ticket.",
    }
    items = {reason: _approved(solo, claim) for reason, claim in claims.items()}
    batch = enqueue(solo, list(items.values()), key_id=record.key_id)
    answer = _results(
        *(
            {"id": item.core.id, "outcome": "written"}
            if reason == "written"
            else {"id": item.core.id, "outcome": "rejected", "reason": reason}
            for reason, item in items.items()
        )
    )
    client, _ = _client([answer])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.written, report.returned, report.left) == (1, 1, 3, 0)
    assert queued(solo) == []
    returned = sorted(
        items[reason].core.id
        for reason in ("approver_cannot_read_scope", "author_name_not_key_person", "revoked_key")
    )
    back = solo.store.list_candidates(solo.reader.person_id)
    assert sorted(item.core.id for item in back) == returned
    assert all(item.core.approval is None and item.signature is None for item in back)
    assert sorted(load_status(solo.directory).returned_for_review) == returned
    # What the server rejected for good is kept as it was sent, in push-queue/rejected under
    # the batch's own file name, readable by its owner only: nothing approved disappears.
    folder = solo.directory / PUSH_QUEUE_DIR / "rejected"
    kept_path = folder / f"{batch.id}.json"
    assert [path.name for path in folder.iterdir()] == [kept_path.name]  # no temporary file
    assert (_mode(folder), _mode(kept_path)) == (0o700, 0o600)
    kept = PushBatch.model_validate_json(kept_path.read_bytes())
    assert kept.items == [items["managed_fields"], items["ruling_source"]]
    assert (kept.id, kept.key_id, kept.created_at) == (batch.id, batch.key_id, batch.created_at)
    assert rejected_ids(solo) == [items["managed_fields"].core.id, items["ruling_source"].core.id]
    # A crash after the items were kept and before the batch file went: the batch is sent
    # again, and the same answer keeps the same file once.
    kept_bytes = kept_path.read_bytes()
    (solo.directory / PUSH_QUEUE_DIR / f"{batch.id}.json").write_text(
        batch.model_dump_json(indent=2) + "\n"
    )
    client, _ = _client([answer])
    push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert queued(solo) == [] and [path.name for path in folder.iterdir()] == [kept_path.name]
    assert kept_path.read_bytes() == kept_bytes


def test_push_all_keeps_the_batch_when_its_rejected_items_cannot_be_kept(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, record = ensure_device_key(solo)
    item = _approved(solo, "Hotfixes skip the queue.")
    batch = enqueue(solo, [item], key_id=record.key_id)
    rejected = {"id": item.core.id, "outcome": "rejected", "reason": "managed_fields"}
    real = push_module._write_atomically

    def full_disk(path: Path, text: str) -> None:
        if path.parent.name == "rejected":
            raise OSError(28, "No space left on device")
        real(path, text)

    monkeypatch.setattr(push_module, "_write_atomically", full_disk)
    client, _ = _client([_results(rejected)])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    # The batch file stays, its items' only copy, to be sent again.
    assert (report.error, report.sent_batches, report.left) == ("OSError", 0, 1)
    assert [each.id for each in queued(solo)] == [batch.id]
    assert rejected_ids(solo) == []


def test_push_all_keeps_a_batch_the_results_do_not_match(solo: Solo) -> None:
    key, record = ensure_device_key(solo)
    one, two = _approved(solo, "Deploys happen on Tuesday."), _approved(solo, "Builds nightly.")
    batch = enqueue(solo, [one, two], key_id=record.key_id)
    foreign = _approved(solo, "Releases are tagged.")
    for results in (
        [{"id": one.core.id, "outcome": "written"}],  # an item missing
        [  # an id not in the batch, returned for review
            {"id": one.core.id, "outcome": "written"},
            {"id": two.core.id, "outcome": "written"},
            {"id": foreign.core.id, "outcome": "rejected", "reason": "revoked_key"},
        ],
        [  # the batch's ids, out of order
            {"id": two.core.id, "outcome": "written"},
            {"id": one.core.id, "outcome": "written"},
        ],
    ):
        client, _ = _client([_results(*results)])
        report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
        assert (report.sent_batches, report.written, report.left) == (0, 0, 1)
        assert report.error == "HTTP 200 mismatched_results"
        assert queued(solo) == [batch]
    assert solo.store.list_candidates(solo.reader.person_id) == []
    assert load_status(solo.directory).server_rejections == {}


def test_push_all_survives_a_batch_another_push_handled(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, record = ensure_device_key(solo)
    folder = solo.directory / PUSH_QUEUE_DIR

    def handled_meanwhile(status: int) -> Answer:
        """An answer given after another kb push or kb add sent and removed the batch."""

        def answer(request: httpx.Request) -> httpx.Response:
            for path in folder.glob("*.json"):
                path.unlink()
            item = _body(request)["items"][0]
            return httpx.Response(
                status, json={"results": [{"id": item["core"]["id"], "outcome": "noop"}]}
            )

        return answer

    for status in (200, 400):
        enqueue(solo, [_approved(solo, f"Deploys happen on day {status}.")], key_id=record.key_id)
        client, _ = _client([handled_meanwhile(status)])
        report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
        assert (report.left, report.error) == (0, None)
        assert queued(solo) == [] and push_module.refused_count(solo) == 0
    # A batch file that vanishes before it is read is one another push sent: it is skipped.
    vanishing = enqueue(solo, [_approved(solo, "Builds run nightly.")], key_id=record.key_id)
    real_read_bytes = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path.name == f"{vanishing.id}.json":
            path.unlink()
            raise FileNotFoundError(path.name)
        return real_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    client, requests = _client([])
    report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
    assert (report.sent_batches, report.left, report.error, requests) == (0, 0, None, [])
    monkeypatch.undo()

    # Any other failure to remove or move the file is recorded by its type; the batch stays.
    kept = enqueue(solo, [_approved(solo, "Releases are tagged.")], key_id=record.key_id)

    def no_unlink(path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(path.name)

    def no_replace(source: Any, target: Any) -> None:
        raise PermissionError("replace")

    for name, failing, answer in (
        ("unlink", no_unlink, _results({"id": kept.items[0].core.id, "outcome": "written"})),
        ("replace", no_replace, _status(400, {"error": "ValidationError"})),
    ):
        target = Path if name == "unlink" else push_module.os
        monkeypatch.setattr(target, name, failing)
        client, _ = _client([answer])
        report = push_all(solo, key=key, key_id=record.key_id, client=client, now=_NOW)
        monkeypatch.undo()
        assert (report.sent_batches, report.refused, report.left) == (0, 0, 1)
        assert report.error == "PermissionError"
        assert queued(solo) == [kept]


def test_enqueue_syncs_the_queue_directory_after_the_rename(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        synced.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    batch = enqueue(solo, [_approved(solo, "Deploys happen on Tuesday.")], key_id="0" * 16)
    folder = solo.directory / PUSH_QUEUE_DIR
    path = folder / f"{batch.id}.json"
    # The file, then the directory holding its new name, so a crash keeps both.
    assert synced == [path.stat().st_ino, folder.stat().st_ino]

    # A platform that cannot open a directory skips that step silently.
    real_open = os.open

    def no_directories(file: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(file).is_dir():
            raise PermissionError(str(file))
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_directories)
    synced.clear()
    later = enqueue(solo, [_approved(solo, "Builds run nightly.")], key_id="0" * 16)
    assert synced == [(folder / f"{later.id}.json").stat().st_ino]
    assert queued(solo) == [batch, later]


def _unapproved(item: Item) -> Item:
    """The approved item as review first had it: an unapproved, unsigned candidate."""
    core = item.core.model_copy(update={"approval": None})
    return item.model_copy(update={"core": core, "signature": None, "signer_key_id": None})


def _batch_file(folder: Path, items: Sequence[Item]) -> Path:
    """One batch of `items` written, owner-only, in `folder` (a refused or rejected one)."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    batch = PushBatch(id=str(ULID()), key_id="0" * 16, created_at=_NOW, items=list(items))
    path = folder / f"{batch.id}.json"
    path.write_text(batch.model_dump_json(indent=2) + "\n")
    path.chmod(0o600)
    return path


def test_drop_tombstoned_counts_each_local_copy_once(solo: Solo) -> None:
    x, y, w, z = (
        _approved(solo, claim)
        for claim in (
            "The cache TTL is 60 seconds.",
            "Builds run nightly.",
            "Rollbacks need a ticket.",
            "Deploys happen on Tuesday.",
        )
    )
    folder = solo.directory / PUSH_QUEUE_DIR
    batch = enqueue(solo, [x, y], key_id="0" * 16)
    queued_path = folder / f"{batch.id}.json"
    refused = _batch_file(folder / push_module.REFUSED_DIR, [x])
    rejected = _batch_file(folder / push_module.REJECTED_DIR, [x, w])
    # X came back for review as a candidate; Z did too, and then expired here.
    solo.store.put_candidate(_unapproved(x))
    solo.store.put_candidate(_unapproved(z))
    solo.store.update_state(z.core.id, status=Status.EXPIRED, actor="review")
    status = load_status(solo.directory)
    status.returned_for_review = [x.core.id, z.core.id]
    save_status(solo.directory, status)

    # X's candidate row, queued item, refused item and rejected item; Z's expired row.
    assert drop_tombstoned(solo, {x.core.id, z.core.id}) == 5
    [left] = queued(solo)
    assert (left.id, left.items) == (batch.id, [y])
    assert _mode(queued_path) == 0o600
    assert not refused.exists()
    assert PushBatch.model_validate_json(rejected.read_bytes()).items == [w]
    assert _mode(rejected) == 0o600
    assert solo.store.get(x.core.id, INGEST_READER) is None
    assert solo.store.get(z.core.id, INGEST_READER) is None
    assert load_status(solo.directory).returned_for_review == []
    # Neither removal wrote a tombstone, and each is audited as this person.
    assert solo.store.tombstones_since(datetime(1970, 1, 1, tzinfo=UTC)) == []
    removals = [
        (e.action, e.item_id, e.actor)
        for e in solo.store.query_audit()
        if e.action in ("discard_candidate", "delete_item")
    ]
    assert sorted(removals) == sorted(
        [
            ("discard_candidate", x.core.id, solo.person_id),
            ("delete_item", z.core.id, solo.person_id),
        ]
    )
    # Every copy is gone, so a second sync of the same ids removes nothing.
    assert drop_tombstoned(solo, {x.core.id, z.core.id}) == 0
    assert drop_tombstoned(solo, set()) == 0
    assert queued(solo) == [left]


def test_drop_copies_counts_an_unreadable_file_even_with_no_ids(solo: Solo) -> None:  # M5a M-4
    folder = solo.directory / PUSH_QUEUE_DIR
    batch = enqueue(solo, [_approved(solo, "Builds run nightly.")], key_id="0" * 16)
    good = folder / f"{batch.id}.json"
    rejected = _batch_file(folder / push_module.REJECTED_DIR, [_approved(solo, "Rollbacks.")])
    rejected.write_bytes(rejected.read_bytes()[:40])  # truncated
    before = {path: path.read_bytes() for path in (good, rejected)}

    assert drop_copies(solo, []) == Dropped(removed=0, unreadable=1)
    assert {path: path.read_bytes() for path in (good, rejected)} == before
    assert drop_tombstoned(solo, []) == 0


def test_a_self_erasure_with_no_local_copy_names_an_unreadable_batch_file(  # M5a M-4
    solo: Solo, capsys: pytest.CaptureFixture[str]
) -> None:
    rejected = _batch_file(
        solo.directory / PUSH_QUEUE_DIR / push_module.REJECTED_DIR,
        [_approved(solo, "Rollbacks need a ticket.")],
    )
    rejected.write_bytes(rejected.read_bytes()[:40])  # truncated: no id of it can be read
    nothing = ErasureReportView(
        command="forget_person",
        subject=solo.person_id,
        summary=None,
        person=None,
        items=[],
        messages=[],
        not_owned=[],
        not_owned_hidden=0,
        surfaces={},
    )

    assert _erase_this_machine(solo, lambda opened: nothing) == 0

    assert capsys.readouterr().err.splitlines() == [
        "this machine: 0 local copies removed and signed out, and 1 batch files could not be "
        "read; kb.toml, the device key, the needs-review records and the harvest cursors "
        "remain; delete this directory to remove them"
    ]
    assert rejected.exists()
