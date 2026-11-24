"""The member's persistent push queue, and `kb push`, which sends it to the team server (spec
Data flows > Member harvest, Error handling > Push queue).

In team mode (`[team] server_url` set) `kb review accept` and `kb add` sign each approved
candidate with the device key and queue it here instead of writing it locally: `queue_sink`
is `accept`'s sink. A batch is one file, `push-queue/<batch id>.json` beside kb.toml, readable
by its owner only, of at most PUSH_BATCH_ITEMS items, and it is its items' only copy until the
server has answered.

`push_all` sends each batch, oldest first, to `POST <server_url>/v1/push`, signed as a whole
by the device key over `payload`, the exact dict both sides sign and verify, and acts on the
answer:

- 200: the results, one per item of the batch in its order (else the batch stays and the
  push fails), are tallied and the file deleted. An item rejected for a reason that can
  pass later (`RETURNED_REASONS`: its own signature is by a key revoked since it was
  queued, its approver does not read its scope yet, or its author name is another
  person's for now) is first put back into the local review queue unapproved and
  unsigned, for a person to approve again: nothing re-signs it, since a revoked key may
  have been compromised and approval stays human. Every other rejection is final: its
  items are kept, as sent, in `push-queue/rejected/<batch file name>` before the batch file
  is deleted, and `kb status` counts them, so nothing a person approved disappears
  silently.
- 400: the batch is invalid and never will be valid; it moves to `push-queue/refused/`.
- 401: the device key was refused; the batch stays, its code is recorded and the loop stops.
- any other status, or no answer: the batch stays, to be sent again (ingest is idempotent),
  and the loop stops.

Two pushes may run at once (a kb add beside a kb push): a batch file the other already
sent and removed counts as handled, and any other failure to read, move or remove a file is
recorded by its type, never raised. What the server rejected or blocked, and the ids put
back for review, are added to harvest-status.json for `kb status`. Nothing here prints; an
error names an exception type or an HTTP status, never a URL or a body.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import AwareDatetime, BaseModel
from ulid import ULID

from hivewise_core.errors import CandidateError, ConfigError, HivewiseError, StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    is_kb_add,
    is_kb_ask,
)
from hivewise_core.keys import sign_payload
from hivewise_core.schema import Item, Status
from hivewise_harvester.harvest import _write_atomically, load_status, save_status
from hivewise_harvester.solo import PUSH_QUEUE_DIR, Solo

__all__ = [
    "PUSH_QUEUE_DIR",
    "PushBatch",
    "PushReport",
    "drop_tombstoned",
    "enqueue",
    "payload",
    "push_all",
    "queue_sink",
    "queued",
    "refused_count",
    "refused_ids",
    "rejected_ids",
    "team_mode",
]

# Where a batch the server refused as invalid (400) is kept, inside the push queue.
REFUSED_DIR = "refused"
# Where the items of a batch the server rejected for good (a 200 rejecting them for a reason
# outside RETURNED_REASONS) are kept, as sent, under the batch's own file name.
REJECTED_DIR = "rejected"
# How many items one batch file holds at most: an accept that queues more (a long document's
# many candidates) writes several, in order. The server refuses a batch of more than its
# MAX_PUSH_ITEMS, five times this, so no batch a member queues ever meets that limit.
PUSH_BATCH_ITEMS = 200
# The reason queue_sink rejects a kb_add candidate with: kb_add is server-side in team mode.
KB_ADD_SERVER_SIDE = "kb_add_server_side"
# The reason queue_sink rejects a question with: a push refuses the kind, and a question is
# approved where it is stored (`review.accept` writes it through ingest, never to the sink).
# A legacy candidate under the kb-ask harvester id, of any kind, is rejected with it too.
KB_ASK_NOT_PUSHED = "kb_ask_not_pushed"
# The codes a 401 from the push route names; any other 401 counts as "unauthorised".
_AUTH_CODES = frozenset({"unknown_key", "revoked_key", "stale_push", "bad_signature"})
# The per-item rejections that can pass later, once the item is approved again: its items
# come back to the local review queue rather than being dropped with the batch.
RETURNED_REASONS = frozenset(
    {"revoked_key", "approver_cannot_read_scope", "author_name_not_key_person"}
)
# The error a 200 whose results are not the batch's items, one each in order, records.
MISMATCHED = "HTTP 200 mismatched_results"

logger = logging.getLogger(__name__)


class PushBatch(BaseModel):
    """One document's approved, signed items, as one accept queued them."""

    id: str  # a ULID: the file names sort in the order the batches were queued
    key_id: str  # the device key when it was queued, for the record; never what is signed
    created_at: AwareDatetime
    items: list[Item]


class PushReport(BaseModel):
    """What one `push_all` did. `rejected` counts rejected items by reason, and a refused
    device key (a 401) under its code; `error` is an exception type name or an HTTP status."""

    sent_batches: int = 0
    written: int = 0
    merged: int = 0
    noop: int = 0
    rejected: dict[str, int] = {}
    blocked: int = 0
    refused: int = 0  # batches moved to push-queue/refused
    returned: int = 0  # items put back into the local review queue (RETURNED_REASONS)
    left: int = 0  # batches still queued
    error: str | None = None


def team_mode(solo: Solo) -> bool:
    """Whether this install pushes to a team server: `[team] server_url` is set."""
    return solo.config.team.server_url is not None


def payload(batch: PushBatch, *, key_id: str, sent_at: datetime) -> dict[str, Any]:
    """The dict a push signs and the server verifies: the key it is signed with now (never
    `batch.key_id`, so a batch queued before a key rotation still verifies), when it is sent,
    and the items as JSON, without the content hash the server computes itself."""
    return {
        "key_id": key_id,
        "sent_at": sent_at.isoformat(),
        "items": [item.model_dump(mode="json", exclude={"content_hash"}) for item in batch.items],
    }


def _folder(solo: Solo) -> Path:
    return solo.directory / PUSH_QUEUE_DIR


def _private_dir(path: Path) -> Path:
    """`path` as a directory only its owner can open."""
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


def _batch_files(folder: Path) -> list[Path]:
    """The batch files directly in `folder`, by name; never a temporary file."""
    if not folder.is_dir():
        return []
    return sorted(
        path
        for path in folder.glob("*.json")
        if path.is_file() and not path.name.startswith(".")  # never a temporary file
    )


def _batch_paths(solo: Solo) -> list[Path]:
    """The queued batch files, by name: the top level only, so a refused batch is not one."""
    return _batch_files(_folder(solo))


def _batch_id(solo: Solo) -> str:
    """A fresh ULID after every queued batch's, so two batches queued within one millisecond
    still sort in the order they were queued."""
    fresh = ULID()
    paths = _batch_paths(solo)
    if paths:
        try:
            latest = ULID.from_str(paths[-1].stem)
        except ValueError:  # not a name enqueue wrote
            return str(fresh)
        if int(fresh) <= int(latest):
            fresh = ULID.from_int(int(latest) + 1)
    return str(fresh)


def enqueue(solo: Solo, items: Sequence[Item], *, key_id: str) -> PushBatch:
    """Queue `items` as one batch: `push-queue/<batch id>.json`, written atomically and
    readable by its owner only, in a directory only its owner can open."""
    _private_dir(_folder(solo))
    batch = PushBatch(
        id=_batch_id(solo), key_id=key_id, created_at=datetime.now(UTC), items=list(items)
    )
    _write_atomically(_folder(solo) / f"{batch.id}.json", batch.model_dump_json(indent=2) + "\n")
    return batch


def _read(path: Path) -> PushBatch | None:
    """The batch in `path`; None when the file is gone, sent and removed by another push.
    StoreError naming only the error type when the file cannot be read, and HivewiseError
    when it is not a batch: a validation error quotes the file."""
    try:
        return PushBatch.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreError(f"push batch unreadable: {type(exc).__name__}") from None
    except ValueError as exc:
        raise HivewiseError(f"{path} is not a push batch: {type(exc).__name__}") from None


def queued(solo: Solo) -> list[PushBatch]:
    """The queued batches, oldest first."""
    return [batch for path in _batch_paths(solo) if (batch := _read(path)) is not None]


def refused_count(solo: Solo) -> int:
    """How many batches the server refused as invalid wait in push-queue/refused."""
    folder = _folder(solo) / REFUSED_DIR
    if not folder.is_dir():
        return 0
    return sum(1 for path in folder.glob("*.json") if path.is_file())


def rejected_ids(solo: Solo) -> list[str]:
    """The ids of the items kept in push-queue/rejected, which the server rejected for good:
    by file name, then in each file's order. A file that cannot be read as a batch is
    skipped, logged by its error type."""
    return _kept_ids(_folder(solo) / REJECTED_DIR, "rejected")


def refused_ids(solo: Solo) -> list[str]:
    """The ids of the items of the batches in push-queue/refused, which the server refused
    as invalid: by file name, then in each file's order. A file that cannot be read as a
    batch is skipped, logged by its error type."""
    return _kept_ids(_folder(solo) / REFUSED_DIR, "refused")


def _kept_ids(folder: Path, what: str) -> list[str]:
    """The ids of the items of the batch files in `folder`, by file name, then in each
    file's order; an unreadable file is skipped, logged as `what` items by its error type."""
    if not folder.is_dir():
        return []
    ids: list[str] = []
    for path in sorted(folder.glob("*.json")):
        if not path.is_file() or path.name.startswith("."):  # never a temporary file
            continue
        try:
            batch = _read(path)
        except HivewiseError as exc:  # StoreError included
            logger.warning("%s items unreadable (%s)", what, type(exc).__name__)
            continue
        if batch is not None:
            ids.extend(item.core.id for item in batch.items)
    return ids


def drop_tombstoned(solo: Solo, item_ids: Collection[str]) -> int:
    """`drop_copies`' count of the copies that went."""
    return drop_copies(solo, item_ids).removed


@dataclass(frozen=True)
class Dropped:
    """What `drop_copies` did: how many copies went, and how many batch files it could not
    read and so left as they are."""

    removed: int
    unreadable: int


def drop_copies(solo: Solo, item_ids: Collection[str]) -> Dropped:
    """Remove every local copy carrying one of `item_ids`, forgotten or retracted on the team
    server; how many copies went, each counted once: a local candidate row (discarded), a
    local expired row (deleted, with no tombstone: a returned candidate keeps its id, so it
    may have expired here, where `kb review requeue` would revive it), and each item of a
    queued batch, a refused batch or a kept rejected batch. Such a file is rewritten
    atomically without those items, or removed once none is left.

    The ids are also pruned from harvest-status.json's returned-for-review list, which only
    names a returned candidate row, so they are not counted. A batch file that cannot be read
    is left as it is, logged by its error type, and counted in `unreadable`. With no ids it
    discards and deletes no row and rewrites no file, but still reads every batch file and
    counts the ones it cannot read, so a lone unreadable file is never missed. It still loads
    harvest-status.json then, so a status file that cannot be read fails closed: it raises
    as `load_status` does, and nothing is written.
    """
    wanted = set(item_ids)
    removed = unreadable = 0
    for item_id in sorted(wanted):
        row = solo.store.get(item_id, INGEST_READER)
        if row is None:
            continue
        if row.status is Status.CANDIDATE:
            solo.store.discard_candidate(item_id, actor=solo.person_id)
            removed += 1
        elif row.status is Status.EXPIRED:
            solo.store.delete_item(item_id, actor=solo.person_id)
            removed += 1
    folder = _folder(solo)
    for path in [
        *_batch_files(folder),
        *_batch_files(folder / REFUSED_DIR),
        *_batch_files(folder / REJECTED_DIR),
    ]:
        dropped = _drop_from(path, wanted)
        if dropped is None:
            unreadable += 1
        else:
            removed += dropped
    status = load_status(solo.directory)
    kept = [item_id for item_id in status.returned_for_review if item_id not in wanted]
    if kept != status.returned_for_review:
        status.returned_for_review = kept
        save_status(solo.directory, status)
    return Dropped(removed=removed, unreadable=unreadable)


def _drop_from(path: Path, wanted: set[str]) -> int | None:
    """Rewrite the batch in `path` without the items `wanted` names, or remove it when none
    is left; how many items went. A file another push removed meanwhile counts none, and
    one that cannot be read is left as it is: None."""
    try:
        batch = _read(path)
    except HivewiseError as exc:  # StoreError included
        logger.warning("push batch not checked for forgotten items (%s)", type(exc).__name__)
        return None
    if batch is None:
        return 0
    left = [item for item in batch.items if item.core.id not in wanted]
    dropped = len(batch.items) - len(left)
    if not dropped:
        return 0
    if left:
        kept = batch.model_copy(update={"items": left})
        _write_atomically(path, kept.model_dump_json(indent=2) + "\n")
    else:
        path.unlink(missing_ok=True)
    return dropped


def queue_sink(solo: Solo, key_id: str) -> Callable[[Sequence[Item]], list[WriteResult]]:
    """`accept`'s sink in team mode: queue the items as one batch (several, in order, of at
    most PUSH_BATCH_ITEMS each, for a document with more), then discard each one's candidate
    row, since the batch file is now its durable copy; one QUEUED result per item.

    A crash between the two leaves the candidates approved: the next accept queues them
    again, and the server's idempotent ingest answers the copy it already has `noop`. A
    `kb_add` candidate is never queued, since kb_add is server-side in team mode: its row
    stays as it is and its result is REJECTED `kb_add_server_side`. Nor is any candidate
    under the kb-ask harvester id (`KB_ASK_HARVESTER_ID`), whatever its kind: a question
    (`is_kb_ask`), a second guard behind `review.accept`, which writes a question through
    ingest and never hands one to the sink, and a legacy candidate harvested under that id
    before M4a reserved it, which stays in the local queue. Its row stays as it is and its
    result is REJECTED `kb_ask_not_pushed`.
    """

    def kept(item: Item) -> str | None:
        """The reason the item is never queued, or None when it is queued."""
        if is_kb_add(item):
            return KB_ADD_SERVER_SIDE
        if is_kb_ask(item) or item.core.author.harvester_id == KB_ASK_HARVESTER_ID:
            return KB_ASK_NOT_PUSHED
        return None

    def sink(items: Sequence[Item]) -> list[WriteResult]:
        pushed = [item for item in items if kept(item) is None]
        if pushed:
            size = PUSH_BATCH_ITEMS
            for start in range(0, len(pushed), size):
                enqueue(solo, pushed[start : start + size], key_id=key_id)
            for item in pushed:
                solo.store.discard_candidate(item.core.id, actor=solo.person_id)
        return [
            WriteResult(id=item.core.id, outcome=WriteOutcome.QUEUED)
            if (reason := kept(item)) is None
            else WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason=reason)
            for item in items
        ]

    return sink


def push_all(
    solo: Solo,
    *,
    key: Ed25519PrivateKey,
    key_id: str,
    client: httpx.Client,
    now: datetime,
) -> PushReport:
    """Send every queued batch, oldest first, signed by `key` (enrolled as `key_id`) and sent
    at `now`; see the module docstring. ConfigError without `[team] server_url`.

    A 200's results are counted only once its file is deleted, so a batch kept for a resend
    is counted by the push that handles it. The rejections and blocks, and the ids put back
    for review, are added to harvest-status.json however the loop ends, best-effort: a
    status file that cannot be read or written is logged by its error type, and the report
    stands.
    """
    server_url = solo.config.team.server_url
    if server_url is None:
        raise ConfigError("kb push needs [team] server_url")
    pusher = _Pusher(
        solo=solo,
        url=f"{server_url.rstrip('/')}/v1/push",
        key=key,
        key_id=key_id,
        client=client,
        now=now,
    )
    try:
        for path in _batch_paths(solo):
            if not pusher.send(path):
                break
    finally:
        pusher.report.left = len(_batch_paths(solo))
        _record(solo, pusher.counted, pusher.returned)
    return pusher.report


@dataclass
class _Pusher:
    """One `push_all` run: what it sends with, and what it has counted so far."""

    solo: Solo
    url: str
    key: Ed25519PrivateKey
    key_id: str
    client: httpx.Client
    now: datetime
    report: PushReport = field(default_factory=PushReport)
    # What harvest-status.json's server_rejections gains, and the ids back for review.
    counted: Counter[str] = field(default_factory=Counter)
    returned: list[str] = field(default_factory=list)

    def send(self, path: Path) -> bool:
        """Send the batch in `path` and act on the answer; whether the loop goes on. A
        failure to move or remove the file is recorded by its type and stops the loop."""
        try:
            return self._send(path)
        except OSError as exc:  # never a traceback after an accept that succeeded
            self.report.error = type(exc).__name__
            return False

    def _send(self, path: Path) -> bool:
        report = self.report
        batch = _read(path)
        if batch is None:  # another push sent it and removed it
            return True
        body = payload(batch, key_id=self.key_id, sent_at=self.now)
        try:
            response = self.client.post(
                self.url, json={**body, "signature": sign_payload(body, self.key)}
            )
        except httpx.HTTPError as exc:
            report.error = type(exc).__name__
            return False
        status = response.status_code
        if status == 400:  # the batch itself is invalid and never will be valid
            refused = _private_dir(_folder(self.solo) / REFUSED_DIR)
            try:
                os.replace(path, refused / path.name)
            except FileNotFoundError:  # another push moved it
                return True
            report.refused += 1
            return True
        if status == 401:  # the device key was refused: every later batch would be too
            code = _auth_code(response)
            self._reject(code)
            report.error = f"HTTP 401 {code}"
            return False
        if status != 200:
            report.error = f"HTTP {status}"
            return False
        try:
            results = _results(response)
        except ValueError as exc:  # not the results the push route answers
            report.error = type(exc).__name__
            return False
        if [r.id for r in results] != [item.core.id for item in batch.items]:
            # Not this batch's answer: deleting the file would lose an item it never named.
            report.error = MISMATCHED
            return False
        rejected = [r for r in results if r.outcome is WriteOutcome.REJECTED]
        later = [r.id for r in rejected if r.reason in RETURNED_REASONS]
        final = [r.id for r in rejected if r.reason not in RETURNED_REASONS]
        try:
            report.returned += len(_return_for_review(self.solo, batch, later))
        except HivewiseError as exc:  # the batch stays: it is these items' only copy
            report.error = type(exc).__name__
            return False
        if final:
            # Before the batch file goes; an OSError keeps the batch, through send().
            _keep_rejected(self.solo, batch, final, name=path.name)
        self.returned.extend(later)  # held ones too: a crash may have lost their record
        path.unlink(missing_ok=True)  # another push may have handled it meanwhile
        report.sent_batches += 1
        for result in results:
            self._tally(result)
        return True

    def _tally(self, result: WriteResult) -> None:
        report = self.report
        match result.outcome:
            case WriteOutcome.WRITTEN:
                report.written += 1
            case WriteOutcome.MERGED:
                report.merged += 1
            case WriteOutcome.NOOP:
                report.noop += 1
            case WriteOutcome.REJECTED:
                self._reject(result.reason or "rejected")
            case WriteOutcome.BLOCKED:
                # Counted once, as blocked; kb status lists it under its reason.
                report.blocked += 1
                self.counted[result.reason or "blocked"] += 1
            case WriteOutcome.QUEUED:  # the server never queues
                pass

    def _reject(self, reason: str) -> None:
        self.report.rejected[reason] = self.report.rejected.get(reason, 0) + 1
        self.counted[reason] += 1


def _auth_code(response: httpx.Response) -> str:
    """The code a 401 names, or "unauthorised" for any other body."""
    try:
        body = response.json()
    except ValueError:  # not JSON
        return "unauthorised"
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code in _AUTH_CODES else "unauthorised"


def _results(response: httpx.Response) -> list[WriteResult]:
    """The per-item results of a 200; ValueError for any other body."""
    body = response.json()
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        raise ValueError("no results")
    return [WriteResult.model_validate(each) for each in results]


def _return_for_review(solo: Solo, batch: PushBatch, ids: Sequence[str]) -> list[str]:
    """Put each item of the batch `ids` names back into the local review queue, with its
    approval, signature and signer key removed; the ids put back. An id the local store
    already holds is left as it is, so a batch sent again after a crash adds nothing."""
    items = {item.core.id: item for item in batch.items}
    stored: list[str] = []
    for item_id in ids:
        item = items.get(item_id)
        if item is None or solo.store.get(item_id, INGEST_READER) is not None:
            continue
        core = item.core.model_copy(update={"approval": None})
        try:
            solo.store.put_candidate(
                item.model_copy(update={"core": core, "signature": None, "signer_key_id": None})
            )
        except CandidateError:
            if solo.store.get(item_id, INGEST_READER) is None:
                raise
            continue  # a push running beside this one put it back first
        stored.append(item_id)
    return stored


def _keep_rejected(solo: Solo, batch: PushBatch, ids: Sequence[str], *, name: str) -> None:
    """Keep the batch's items `ids` names, as they were sent, in push-queue/rejected/<name>:
    the batch's own id, key and time with only those items, written atomically, readable by
    its owner only, in a directory only its owner can open. The server rejected them for
    good, and nothing a person approved disappears silently. A resent batch writes the same
    file again."""
    wanted = set(ids)
    kept = batch.model_copy(update={"items": [i for i in batch.items if i.core.id in wanted]})
    folder = _private_dir(_folder(solo) / REJECTED_DIR)
    _write_atomically(folder / name, kept.model_dump_json(indent=2) + "\n")


def _record(solo: Solo, counted: Counter[str], returned: Sequence[str]) -> None:
    """Add `counted` to harvest-status.json's server rejections and `returned` to its
    returned-for-review ids, each id once, keeping only the ids the local queue still holds
    unapproved; written only when that changes anything. Best-effort, as a withdrawal saves
    spend."""
    try:
        status = load_status(solo.directory)
        before = status.model_copy(deep=True)
        for reason, count in counted.items():
            status.server_rejections[reason] = status.server_rejections.get(reason, 0) + count
        waiting = {
            item.core.id
            for item in solo.store.list_candidates(solo.reader.person_id)
            if item.core.approval is None
        }
        ids = dict.fromkeys([*status.returned_for_review, *returned])
        status.returned_for_review = [item_id for item_id in ids if item_id in waiting]
        if status != before:
            save_status(solo.directory, status)
    except (HivewiseError, OSError) as exc:
        logger.warning("harvest status not updated (%s)", type(exc).__name__)
