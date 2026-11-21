"""A member's own proof of their Slack account: a link code shown on a signed-in page and
typed into Slack.

The page proves the person and Slack's signature proves the Slack user who typed the code.
A code is one sealed value, valid SLACK_CODE_TTL, holding the person, their stored Slack id
and link time, and the time it was issued. It is dead once the person's Slack link changes:
redeeming it requires the id and link time to be unchanged and no LINK_CHANGES audit row on
the person at or after its issue time (ruling R5-2), and every redemption writes
`link_slack` and stores a new link time, so a code links once. No table holds a code.

A code is a secret: it is never logged, audited, sent to Slack or passed to a model; only the
signed-in page that issued it shows it. So any text typed into Slack that holds a sealed
value's MAC, in any position and whatever is glued to it (`codes_in`), is a link attempt and
nothing else, and every code in it is redeemed (`redeem_codes`; rulings T8-2 and FR-1).
"""

from __future__ import annotations

import re
import string
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from hivewise_core.identities import link_slack
from hivewise_core.ingest_context import audit
from hivewise_core.records import Person
from hivewise_server.context import ServerContext
from hivewise_server.session import seal, unseal
from hivewise_server.slack.replies import CODE_REFUSED, LINKED, LINKED_ELSEWHERE

# How long a code may wait to be typed into Slack.
SLACK_CODE_TTL = timedelta(minutes=10)
# The audit actions that can change a person's Slack link, each with `related_id` the changed
# person: `link_slack` is a redemption's own; `unlink_slack` is written by a redemption and by
# PATCH /v1/persons on a person whose claim a link cleared; `update_person` is every PATCH of
# the person, which names no field, so every one counts.
LINK_CHANGES = frozenset({"link_slack", "unlink_slack", "update_person"})
# A sealed value's MAC (`seal`): 64 lowercase hex digits, after its "." and its payload.
# Matched only at a fixed place and length, so it never backtracks (ruling R7-1).
CODE_MAC = re.compile(r"[0-9a-f]{64}")
# The characters of a sealed value's payload: unpadded base64url.
PAYLOAD_CHARS = frozenset(string.ascii_letters + string.digits + "-_")
# The longest payload a link code can have. Its sealed JSON (a person id, a Slack id, two ISO
# times, the expiry and the purpose) is well under 384 characters, so under 512 as base64url.
# It bounds the start offsets tried before each MAC, so a search is linear in the text.
CODE_PAYLOAD_MAX = 512


class Redeemed(BaseModel):
    """What typing a code did: `linked` the code's person, `refused` it, or found the Slack
    account `taken` by another person (nothing spent)."""

    model_config = ConfigDict(frozen=True)

    outcome: Literal["linked", "refused", "taken"]
    person_id: str | None = None


def _linked_at(person: Person) -> str:
    """The person's stored link time, ISO, or "" with none."""
    linked_at = person.identities.slack_linked_at
    return "" if linked_at is None else linked_at.isoformat()


def _sealed_state(person: Person) -> tuple[str, str]:
    """What a code seals of the person's link: their stored Slack id ("" with none) and link
    time."""
    return person.identities.slack_user_id or "", _linked_at(person)


class Codes(BaseModel):
    """What `codes_in` found: `seen`, whether any text holds a "." followed by 64 lowercase
    hex digits (a sealed value's MAC, live or not); `codes`, each distinct link code in them
    that unseals now, in the order found."""

    model_config = ConfigDict(frozen=True)

    seen: bool
    codes: tuple[str, ...]


def codes_in(ctx: ServerContext, *texts: str) -> Codes:
    """Every link code in `texts` (a Slack request's raw text and its cleaned text), whatever
    is glued to it and wherever it is (ruling FR-1).

    Each "." followed by exactly 64 lowercase hex digits (CODE_MAC, whatever follows them) is
    a mark. For each mark every start offset in the run of PAYLOAD_CHARS before the ".", at
    most CODE_PAYLOAD_MAX characters back, is tried, and each candidate that `unseal` accepts
    for the purpose "slack" is kept. So a code glued after other base64url characters (Slack's
    `_italics_`, a hyphen, a word a dropped format character or mention joined to it) is
    found, and so is every code after a dead one. One clock read; linear in the text."""
    now = ctx.clock()
    seen = False
    codes: list[str] = []
    for text in texts:
        dot = text.find(".")
        while dot != -1:
            end = dot + 65
            if CODE_MAC.fullmatch(text, dot + 1, end) is not None:
                seen = True
                start = dot
                while (
                    start > 0
                    and dot - start < CODE_PAYLOAD_MAX
                    and text[start - 1] in PAYLOAD_CHARS
                ):
                    start -= 1
                for offset in range(start, dot):
                    candidate = text[offset:end]
                    if candidate in codes:
                        continue
                    payload = unseal(candidate, secret=ctx.session_secret, now=now, purpose="slack")
                    if payload is not None:
                        codes.append(candidate)
            dot = text.find(".", dot + 1)
    return Codes(seen=seen, codes=tuple(codes))


def issue_code(ctx: ServerContext, person: Person) -> str:
    """A new code for `person`: their id, Slack id and link time and its issue time `iat`,
    sealed for the purpose "slack" for SLACK_CODE_TTL, at one read of the clock."""
    now = ctx.clock()
    sid, at = _sealed_state(person)
    return seal(
        {"person_id": person.person_id, "sid": sid, "at": at, "iat": now.isoformat()},
        secret=ctx.session_secret,
        now=now,
        ttl=SLACK_CODE_TTL,
        purpose="slack",
    )


class _Code(BaseModel):
    """The fields an unexpired code seals, each of its type."""

    model_config = ConfigDict(frozen=True)

    person_id: str
    sid: str
    at: str
    iat: datetime


def _read_code(ctx: ServerContext, code: str, now: datetime) -> _Code | None:
    """The fields of `code` when it is ASCII and unseals as an unexpired code for the purpose
    "slack" whose `person_id`, `sid`, `at` and `iat` are each a string, `iat` an aware ISO
    time; else None."""
    if not code.isascii():
        return None
    payload: dict[str, Any] | None = unseal(
        code, secret=ctx.session_secret, now=now, purpose="slack"
    )
    if payload is None:
        return None
    fields = [payload.get(name) for name in ("person_id", "sid", "at", "iat")]
    if not all(isinstance(value, str) for value in fields):
        return None
    person_id, sid, at, issued = (str(value) for value in fields)
    try:
        iat = datetime.fromisoformat(issued)
    except ValueError:
        return None
    if iat.tzinfo is None or iat.utcoffset() is None:
        return None
    return _Code(person_id=person_id, sid=sid, at=at, iat=iat)


def _matches(code: _Code, person: Person, now: datetime) -> bool:
    """Whether the person's Slack id and link time are still what the code sealed, and the
    link was not made at `now` itself (a code redeemed at the instant of the link it seals
    would leave the link time unchanged, and could be redeemed again)."""
    if (code.sid, code.at) != _sealed_state(person):
        return False
    return code.at == "" or datetime.fromisoformat(code.at) != now


def _redeem(ctx: ServerContext, code: _Code, slack_user: str, now: datetime) -> Redeemed:
    """The redemption's one batch: every person read again, the code checked against the
    re-read person and the audit rows since its issue, then the link stored. A refusal or a
    taken account leaves the batch with nothing written."""
    refused = Redeemed(outcome="refused")
    with ctx.store.batch():
        stored = ctx.store.list_persons()
        person = next((p for p in stored if p.person_id == code.person_id), None)
        if person is None or not _matches(code, person, now):
            return refused
        changed = any(
            event.action in LINK_CHANGES and event.related_id == person.person_id
            for event in ctx.store.query_audit(since=code.iat)
        )
        if changed:
            return refused
        others = [p for p in stored if p.person_id != person.person_id]
        try:
            linked, cleared = link_slack(person, others, slack_user, now=now)
        except ValueError:
            return Redeemed(outcome="taken", person_id=person.person_id)
        # A redemption always moves the link time, even when the id is unchanged, so the code
        # is dead after one use.
        linked = linked.replace(identities=linked.identities.replace(slack_linked_at=now))
        actor = person.person_id
        ctx.store.put_person(linked, actor=actor)
        audit(ctx.store, action="link_slack", item_id=None, actor=actor, related_id=actor, now=now)
        for other in cleared:
            ctx.store.put_person(other, actor=actor)
            audit(
                ctx.store,
                action="unlink_slack",
                item_id=None,
                actor=actor,
                related_id=other.person_id,
                now=now,
            )
    return Redeemed(outcome="linked", person_id=person.person_id)


def redeem_code(ctx: ServerContext, code: str, slack_user: str) -> Redeemed:
    """Link `slack_user`, whom Slack's signature proves typed `code`, to the code's person.

    `refused` for a code that is not ASCII, does not unseal as an unexpired code for the
    purpose "slack", seals a field of another type (an `iat` that is no aware ISO time
    included) or a person no longer stored, or whose Slack id and link time are not the
    person's now; also when its link time is the clock's now. Then, in one batch that reads
    every person again: the same check on the re-read person; `refused` when any audit row
    at or after the code's issue time records a LINK_CHANGES action on the person; `taken`
    when another person holds `slack_user` linked; else the person is linked with the link
    time `now`, audited `link_slack`, and each person who only claimed the id is cleared,
    audited `unlink_slack`. Nothing is written for a refusal or a taken account.

    A refusal is audited `refused_link_slack` as `anonymous`, and a taken account as the
    code's person, each outside any batch and holding no part of the code or the Slack id.
    `now` is one read of the clock, at the start.
    """
    now = ctx.clock()
    read = _read_code(ctx, code, now)
    person = None if read is None else ctx.store.get_person(read.person_id)
    if read is None or person is None or not _matches(read, person, now):
        redeemed = Redeemed(outcome="refused")
    else:
        redeemed = _redeem(ctx, read, slack_user, now)
    if redeemed.outcome != "linked":
        actor = redeemed.person_id if redeemed.outcome == "taken" else None
        _refused(ctx, actor=actor or "anonymous", now=now)
    return redeemed


def _refused(ctx: ServerContext, *, actor: str, now: datetime) -> None:
    """One `refused_link_slack` audit row, holding no part of any code, outside any batch."""
    audit(ctx.store, action="refused_link_slack", item_id=None, actor=actor, now=now)


def redeem_codes(ctx: ServerContext, found: Codes, slack_user: str) -> Redeemed:
    """Every code `codes_in` found redeemed for `slack_user`, in order (`redeem_code`), so
    none stays live where the text was seen (ruling FR-1); what the first that linked did,
    else what the first did. With none, a mark that unsealed as no code: `refused`, audited
    `refused_link_slack` as `anonymous`. A code `taken` spends nothing (ruling R2-3)."""
    results = [redeem_code(ctx, code, slack_user) for code in found.codes]
    if not results:
        _refused(ctx, actor="anonymous", now=ctx.clock())
        return Redeemed(outcome="refused")
    return next((r for r in results if r.outcome == "linked"), results[0])


def redeemed_text(ctx: ServerContext, redeemed: Redeemed) -> str:
    """What Slack shows the typist: LINKED with the person's id, LINKED_ELSEWHERE, or
    CODE_REFUSED with the link page's URL."""
    if redeemed.outcome == "linked":
        return LINKED.format(person_id=redeemed.person_id)
    if redeemed.outcome == "taken":
        return LINKED_ELSEWHERE
    return CODE_REFUSED.format(url=ctx.public_url)
