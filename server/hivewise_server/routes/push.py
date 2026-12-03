"""A member's push: POST /v1/push, a batch of approved items signed as a whole by an enrolled
device key (spec Data flows > Member harvest).

It takes no bearer and no session: the device key is the credential. The batch signature is
verified over the object as received, less its signature, and never over a re-dumped model:
pydantic would write a UTC time as `...Z` where the member wrote `+00:00`, and an Item dump
adds `content_hash`. Then every item is an Item, or the request is a bad body, before any is
handled. Each item is then bound to the key's person and refused, audited
`reject_<reason>` and never ingested, when it carries U+0000, an id not of the item-id shape
(`ITEM_ID_PATTERN`), a time that overflows on conversion to UTC (`time_range`), the kb-add
marker, the kb-ask harvester id (of any kind), a team source's marker (`source:<name>`), the
kb-rule marker, a ruling source or a source type no member path writes
(`MEMBER_SOURCE_TYPES`), the open_question kind or a server-managed field other than as the
member's accept path leaves it, or no approval, or names another approver, author or author
name than the key's person (a configured source's name included), or an id the server holds
as a candidate. Every other item goes through ingest, whose step 1 verifies its own
signature.

Every field outside the signed core is the server's (spec Item schema), so a pushed item
carries the core, its signature and signer key id, and only the flags the member's own
privacy pipeline sets (`PIPELINE_FLAGS`); every other managed field must be as an approved
candidate has it on the member's machine: status candidate and the rest their defaults.

Every store call runs as the key's person under `acting_for(None)`: no on-behalf-of. A
transient store failure answers 409 for the whole request, never a per-item rejection: the
batch file is the member's only copy, and a rejection would make the member drop it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hivewise_core.errors import StoreError
from hivewise_core.ingest import WriteOutcome, WriteResult, ingest
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    SOURCE_PREFIX,
    IngestContext,
    audit,
    is_kb_add,
    is_kb_rule,
)
from hivewise_core.keys import (
    KEY_ID_PATTERN,
    canonical_payload,
    generate_private_key,
    is_signature_text,
    public_key_text,
    verify_canonical,
)
from hivewise_core.portable.layout import check_times
from hivewise_core.privacy.pipeline import MEMBER_SOURCE_TYPES, PIPELINE_FLAGS
from hivewise_core.records import KeyRecord, Person
from hivewise_core.schema import ITEM_ID_PATTERN, Item, Kind, Status, normalise_claim
from hivewise_core.scopes import ScopeGraph
from hivewise_server.context import ServerContext
from hivewise_server.errors import BodyInvalid
from hivewise_server.handlers import holds_nul
from hivewise_server.routes import RouteSpec, ctx_of, json_body

# How far a batch's sent_at may be from the server's clock, either way.
PUSH_WINDOW = timedelta(hours=1)
# How many items a batch may carry: five times the 200 a member queues at most (the
# harvester's PUSH_BATCH_ITEMS), so a member never meets it. A batch with more is a bad body,
# refused before canonicalisation and before any key is read, alike for every key id.
MAX_PUSH_ITEMS = 1000
# The fields a member sets: the signed core, its signature, and its pipeline's flags.
_MEMBER_FIELDS = frozenset({"core", "signature", "signer_key_id", "flags"})
# The public half of a key made at start and never kept: a batch naming an unknown key id is
# verified against it, and its result discarded, so an unknown key costs what a known one
# does.
_NO_ONES_KEY = public_key_text(generate_private_key())


def _as_accepted(item: Item) -> bool:
    """Whether every server-managed field is as the member's accept path leaves an approved
    candidate: only pipeline flags, status candidate, and every other field (each one Item
    has, so a field added later is checked too) its default."""
    if not set(item.flags) <= PIPELINE_FLAGS:
        return False
    for name, field in Item.model_fields.items():
        if name in _MEMBER_FIELDS:
            continue
        accepted = (
            Status.CANDIDATE if name == "status" else field.get_default(call_default_factory=True)
        )
        if getattr(item, name) != accepted:
            return False
    return True


class PushBody(BaseModel):
    """The body as received: plain strings and dicts, so pydantic hands back the values the
    member signed unchanged."""

    model_config = ConfigDict(extra="forbid")

    key_id: str
    sent_at: str
    items: list[dict[str, Any]]
    signature: str


def _sent_at(text: str) -> datetime | None:
    """The time `text` gives with a UTC offset; None for any other text."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return None if moment.utcoffset() is None else moment


def _refused(ctx: ServerContext, key_id: str, code: str) -> Response:
    """401 with the fixed code, audited `refused_push` first, outside any batch."""
    audit(
        ctx.store,
        action="refused_push",
        item_id=None,
        related_id=key_id,
        actor=f"key:{key_id}",
        now=ctx.clock(),
    )
    return JSONResponse({"error": code}, status_code=401)


def _items(received: list[dict[str, Any]]) -> list[Item]:
    """Every item dict as an Item; BodyInvalid, which never carries pydantic's message (it
    quotes each failing field's input), for any that is not one."""
    try:
        return [Item.model_validate(each) for each in received]
    except ValueError:  # pydantic's ValidationError
        raise BodyInvalid() from None


def _strings(value: object) -> Iterator[str]:
    """Every string anywhere in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, each in value.items():
            yield from _strings(key)
            yield from _strings(each)
    elif isinstance(value, list):
        for each in value:
            yield from _strings(each)


class _Binding:
    """What binds a batch's items to its key's person: the person's own normalised display
    name, and every name another stored person holds as a display or speaker name, and every
    configured team source's name, the name each unattributed item of that source carries."""

    def __init__(
        self, key: KeyRecord, persons: list[Person], source_names: Collection[str] = ()
    ) -> None:
        self.person_id = key.person_id
        own = next((p for p in persons if p.person_id == key.person_id), None)
        self.own_name = None if own is None else normalise_claim(own.display_name)
        self.others = {
            normalise_claim(name)
            for person in persons
            if person.person_id != key.person_id
            for name in (person.display_name, *person.identities.speaker_names)
        }
        self.others |= {normalise_claim(name) for name in source_names}

    def refusal(self, item: Item, received: dict[str, Any]) -> str | None:
        """Why the item is refused before ingest, or None; see the module docstring."""
        core = item.core
        if holds_nul(_strings(received)):
            return "nul_character"  # Postgres TEXT and JSONB cannot hold it
        if re.fullmatch(ITEM_ID_PATTERN, core.id) is None:
            # Every route answers an id of another shape as absent, so no one could forget,
            # retract, confirm or settle the item, and its raw text would reach terminals.
            return "id_shape"
        try:
            check_times(item)
        except ValueError:
            # A time that overflows on conversion to UTC: no adapter stores it to read back.
            return "time_range"
        if is_kb_add(item):
            return "kb_add_marker"  # a kb_add candidate is server-side in team mode
        if core.author.harvester_id == KB_ASK_HARVESTER_ID:
            # Of any kind: only the server's kb_ask writes this id, and the queues trust it.
            return "kb_ask_marker"
        if core.author.harvester_id.startswith(SOURCE_PREFIX):
            return "source_marker"  # only a team source's harvest writes it, on the server
        if is_kb_rule(item):
            return "kb_rule_marker"
        if any(source.type == "ruling" for source in core.sources):
            return "ruling_source"  # only kb rule writes one, at the ruling authority
        if any(source.type not in MEMBER_SOURCE_TYPES for source in core.sources):
            # Each type starts an item at its own authority; no member connector writes this.
            return "source_type"
        if core.kind is Kind.OPEN_QUESTION:
            return "open_question"  # only kb_ask opens a question
        if not _as_accepted(item):
            return "managed_fields"  # only the server fills them, the pipeline flags aside
        if core.approval is None:
            return "unapproved"  # ingest takes approved candidates only
        if core.approval.approver != self.person_id:
            return "approver_not_key_person"
        if core.author.person_id != self.person_id:
            return "author_not_key_person"
        name = normalise_claim(core.author.display_name)
        if name in self.others and name != self.own_name:
            # Tombstones are keyed under the author's name too: a forged one would let a
            # later forget block that person's own copies.
            return "author_name_not_key_person"
        return None


async def push(request: Request) -> Response:
    """POST /v1/push: `{"results": [WriteResult...]}`, one per item, in order.

    A body past MAX_BODY_BYTES is 413, unread. A body holding more than MAX_JSON_NODES values
    (`json_body`), a batch of more than MAX_PUSH_ITEMS items, a key id not of key_id_for's
    shape, a sent_at without a UTC offset, or a signature not of the shape sign_payload
    writes (`is_signature_text`) is a bad body (400, nothing audited), before the body is
    canonicalised and before any key is read, so it is answered alike for every key id.
    Every refusal of the key is 401 with a fixed code, audited `refused_push` on the key id:
    an unknown key, and a known one whose signature does not verify over the received body
    less its signature, are both `unknown_key`. Both run the same canonicalisation and
    verification (an unknown key's against a key no one holds), so the answers are identical
    and the work the same up to the key's store hit or miss. Only a batch that verifies
    learns `revoked_key` (so the key's holder keeps the CLI's re-enrol path), or `stale_push`
    for a sent_at more than an hour from the server's clock either way. A result names its
    target, or says what holds its id, only when the key's person reads that scope (see
    `_shown`): ingest answers an id any item's merged sources record `noop` naming that
    item, and an id another row holds `id_conflict`, whatever the scope.
    """
    ctx = ctx_of(request)
    ctx.refresh_owners()  # as resolve_caller does, before any acting block
    body = await json_body(request, PushBody)
    if len(body.items) > MAX_PUSH_ITEMS:
        raise BodyInvalid()
    sent_at = _sent_at(body.sent_at)
    shaped = re.fullmatch(KEY_ID_PATTERN, body.key_id) is not None
    if not shaped or sent_at is None or not is_signature_text(body.signature):
        raise BodyInvalid()
    store = ctx.store
    with store.acting_for(None):
        # Canonicalised before the key is read, and verified whether or not the key is
        # stored (an unknown key against a key no one holds), so every key id gets the same
        # answer from the same work, up to the store's hit or miss.
        received = {"key_id": body.key_id, "sent_at": body.sent_at, "items": body.items}
        canonical = canonical_payload(received)
        key = store.get_key(body.key_id)
        public = _NO_ONES_KEY if key is None else key.public_key
        verified = canonical is not None and verify_canonical(canonical, body.signature, public)
        if key is None or not verified:
            # Only the key's holder learns that a key id is enrolled, or anything of its
            # state.
            return _refused(ctx, body.key_id, "unknown_key")
        if key.revoked_at is not None:
            return _refused(ctx, body.key_id, "revoked_key")
        if abs(ctx.clock() - sent_at) > PUSH_WINDOW:
            return _refused(ctx, body.key_id, "stale_push")
        items = _items(body.items)
        sources = [source.name for source in ctx.config.sources]
        binding = _Binding(key, store.list_persons(), sources)
        context = ctx.ingest_context(server_side=False)
        results = [
            _handle(
                ctx, item, binding.refusal(item, each), person_id=key.person_id, context=context
            )
            for item, each in zip(items, body.items, strict=True)
        ]
        graph = ctx.graph()
        answered = [_shown(ctx, result, person_id=key.person_id, graph=graph) for result in results]
    return JSONResponse({"results": [result.model_dump(mode="json") for result in answered]})


def _handle(
    ctx: ServerContext,
    item: Item,
    refusal: str | None,
    *,
    person_id: str,
    context: IngestContext,
) -> WriteResult:
    """Refuse the item, audited `reject_<reason>` outside any batch, or ingest it as the
    key's person.

    An id the server holds as a candidate row (a kb_add candidate, or one the operator's CLI
    harvested on the team store; a pushed item never has one) is refused `id_conflict`, so a
    push can never discard another person's queued candidate by naming its id.

    Any store failure inside ingest may be transient (a lost connection), so it answers 409
    for the whole request, whatever its subclass: a CandidateError would otherwise be a 400
    and a NotFound a 404, and either would make the member set its only copy aside. The
    items written before it answer `noop` on the resend.
    """
    store = ctx.store
    if refusal is None:
        row = store.get(item.core.id, INGEST_READER)
        if row is not None and row.status is Status.CANDIDATE:
            refusal = "id_conflict"
    if refusal is None:
        try:
            [result] = ingest(store, [item], actor=person_id, context=context)
        except StoreError as exc:
            raise StoreError(type(exc).__name__) from exc
        return result
    # The audit log names ids only: an id of another shape (a NUL among them; the log is
    # Postgres too) is audited naming no item.
    item_id = item.core.id if re.fullmatch(ITEM_ID_PATTERN, item.core.id) else None
    audit(store, action=f"reject_{refusal}", item_id=item_id, actor=person_id, now=ctx.clock())
    return WriteResult(id=item.core.id, outcome=WriteOutcome.REJECTED, reason=refusal)


def _shown(
    ctx: ServerContext, result: WriteResult, *, person_id: str, graph: ScopeGraph
) -> WriteResult:
    """The result as the key's person may see it: what holds the item's id, and any target,
    only when they read its scope.

    An id already held (a `noop`, or an `id_conflict` rejection) is held by the target it was
    merged into, else by its own row. Held where the key's person cannot read, it is
    answered `noop` naming nothing, whatever holds it: a live item, a queued candidate and a
    merged duplicate answer alike, so a push says that an id is taken and nothing of what,
    where or whose (the reason stays in the audit log). A candidate waits in its reviewer's
    private queue, so only its author reads it, whatever its scope. A push still tells a
    taken id from one no record holds, which is written.
    """
    taken = result.outcome is WriteOutcome.NOOP or result.reason == "id_conflict"
    if not taken and result.target_id is None:
        return result
    holder = ctx.store.get(result.target_id or result.id, INGEST_READER)
    if holder is not None and _reads(holder, person_id=person_id, graph=graph):
        return result
    if taken:
        return WriteResult(id=result.id, outcome=WriteOutcome.NOOP)
    return result.model_copy(update={"target_id": None})


def _reads(holder: Item, *, person_id: str, graph: ScopeGraph) -> bool:
    """Whether the key's person may learn what holds an id: a candidate only when they
    authored it, any other item when they read its scope."""
    if holder.status is Status.CANDIDATE:
        return holder.core.author.person_id == person_id
    return graph.can_read(person_id, str(holder.core.scope))


ROUTES: list[RouteSpec] = [
    ("/v1/push", ["POST"], push),
]
