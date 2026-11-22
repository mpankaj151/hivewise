"""Persons over HTTP: who a caller sees, and the admin API, the only path by which a person's
teams, org, admin flag, display name and linked identities (but `notify_email`, which sign-in
alone sets) change after sign-in (spec Identity and scopes > People).

Every handler resolves its caller, then reads its body (its only await), then runs its store
calls inside the caller's one acting block. A bot neither reads nor administers persons: it is
refused `humans_only` on every route here. A person-bound agent token or an on-behalf-of caller
reads as its person but administers nothing: like any caller without the authority, it is
answered as an unknown id is, and audited. Text holding U+0000, the path's id included, is
refused before any store call. Sign-in alone sets `oidc_subject`; nothing here edits it.
Every write re-reads the persons it checks inside its batch, which on Postgres holds the
writer lock, so two servers' writes never together break a check either passed alone.

A speaker name is linked only by a confirmation that names it, never by matching an item's
author, and names compare normalised, as the push binding compares them. One another stored
person holds, as a display name or a confirmed speaker name, is that person's (the push
binding refuses it to anyone else), so only an admin confirms it. Nor does an admin rename
anyone to it: display names stay unique, as sign-in makes them.

A person is erased over HTTP (`POST /v1/persons/{person_id}/forget`, spec Erasure >
`kb forget --person`) by themself or an admin, and the messages that were addressed to them
read again later by an admin alone (`GET /v1/persons/{person_id}/erasure`, decision 11). Both
are human-only, and their authority is core's (`authorise_person_erasure`,
`erasure_status`): anyone else is audited there and answered as an unknown id is.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator
from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.erasure import erasure_status, forget_person_reported
from hivewise_core.errors import ConfigError, NotFound
from hivewise_core.identities import link_slack
from hivewise_core.ingest_context import audit
from hivewise_core.questions import reroute_open_questions
from hivewise_core.records import Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import normalise_claim
from hivewise_core.scopes import ScopeGraph
from hivewise_server.context import ServerContext
from hivewise_server.handlers import EmptyArgs, refuse_nul
from hivewise_server.identity import DISPLAY_NAME_LIMIT, name_held
from hivewise_server.principals import Caller, forbid, resolve_caller
from hivewise_server.routes import (
    RouteSpec,
    _human,
    ctx_of,
    envelope,
    json_body,
    run_handler,
)

# What a refusal of text holding U+0000 names, on every persons route.
PERSONS_API_TEXT = "persons API text"
# The fields only an admin sets; a person also sets their own Slack and git identities,
# though their own Slack id stays a claim until an admin links it.
ADMIN_FIELDS = frozenset({"display_name", "teams", "org", "admin"})
# Every text a person record holds is one line of at most sign-in's display-name length: a
# display name longer is cut to it, an identifier longer refused.
TEXT_LIMIT = DISPLAY_NAME_LIMIT
# How many speaker names one person may hold: the push binding normalises every one of every
# person on every push.
SPEAKER_NAMES_MAX = 32

Action = Literal[
    "list_persons", "get_person", "update_person", "confirm_speaker_name", "unlink_speaker_name"
]


class PersonView(BaseModel):
    """A person as a co-member sees them: no linked identities."""

    person_id: str
    display_name: str
    teams: list[str]
    org: str | None
    admin: bool


class UpdatePersonBody(BaseModel):
    """The fields to set; one left out is unchanged. Null clears `org`, `slack_user_id` or
    `git_email`, and is no value for the others."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    teams: list[str] | None = None
    org: str | None = None
    admin: bool | None = None
    slack_user_id: str | None = None
    git_email: str | None = None

    @model_validator(mode="after")
    def _not_null(self) -> Self:
        given = self.model_fields_set
        if any(
            name in given and value is None
            for name, value in (
                ("display_name", self.display_name),
                ("teams", self.teams),
                ("admin", self.admin),
            )
        ):
            raise ValueError("display_name, teams and admin take a value")
        return self


class SpeakerNameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str


def visible_persons(caller: Caller, graph: ScopeGraph, persons: Sequence[Person]) -> list[Person]:
    """The persons of `persons` the caller sees: every one to an admin; else those who read
    at least one of the caller's scopes, so the caller too."""
    if caller.admin:
        return list(persons)
    sharing = {pid for scope in caller.reader.scopes or () for pid in graph.readers_of(scope)}
    return [person for person in persons if person.person_id in sharing]


def _shown(caller: Caller, person: Person) -> Person | PersonView:
    """The person as the caller sees them: the whole record to themself or to an admin, else
    the public view."""
    if caller.admin or caller.person_id == person.person_id:
        return person
    return _public(person)


def _public(person: Person) -> PersonView:
    return PersonView(
        person_id=person.person_id,
        display_name=person.display_name,
        teams=person.teams,
        org=person.org,
        admin=person.admin,
    )


def _line(what: str, text: str) -> str:
    """`text` as one safe line; ValueError(`<what> is empty`) when nothing is left."""
    line = one_line_safe(text)
    if not line:
        raise ValueError(f"{what} is empty")
    return line


def _identifiers(body: UpdatePersonBody) -> list[tuple[str, str]]:
    """The identifiers the body sets, each with the name its refusal gives it."""
    named = [("a team", team) for team in body.teams or ()]
    for name, value in (
        ("org", body.org),
        ("slack_user_id", body.slack_user_id),
        ("git_email", body.git_email),
    ):
        if value is not None:
            named.append((name, value))
    return named


def _refuse_overlong(
    ctx: ServerContext,
    caller: Caller,
    person_id: str,
    action: Action,
    identifiers: Sequence[tuple[str, str]],
) -> None:
    """Refuse an identifier longer than TEXT_LIMIT characters once one safe line:
    ValueError(`<name> is longer than ...`), audited `refused_<action>` on the person,
    outside any batch.

    An identifier is never cut: two team or org ids sharing their first TEXT_LIMIT
    characters would become one scope, whose items each member would then read; a cut
    speaker name would leave the full name unbound, so a push could author under it; and a
    cut email or Slack id is another identifier.
    """
    for name, text in identifiers:
        if len(one_line_safe(text)) > TEXT_LIMIT:
            audit(
                ctx.store,
                action=f"refused_{action}",
                item_id=None,
                related_id=person_id,
                actor=caller.actor,
                now=ctx.clock(),
            )
            raise ValueError(f"{name} is longer than {TEXT_LIMIT} characters")


def _humans_only(ctx: ServerContext, caller: Caller, action: Action, person_id: str | None) -> None:
    """Refuse a bot `humans_only`, audited `refused_<action>` on the person's id when it is a
    stored person's, so no other path text reaches the ids-only log."""
    if caller.is_bot:
        stored = person_id is not None and ctx.store.get_person(person_id) is not None
        forbid(ctx, caller, "humans_only", action=action, related_id=person_id if stored else None)


def _authorise(
    ctx: ServerContext, caller: Caller, person_id: str, action: Action, *, admin_only: bool
) -> None:
    """Let the caller change the stored person: an admin may change anyone, and the person in
    person themself unless `admin_only`. Anyone else, and an unknown id, are NotFound alike,
    audited `refused_<action>` (on the id only when it is a stored person's)."""
    _humans_only(ctx, caller, action, person_id)
    known = ctx.store.get_person(person_id) is not None
    authorised = caller.is_human and (
        caller.admin or (not admin_only and caller.person_id == person_id)
    )
    if not known or not authorised:
        audit(
            ctx.store,
            action=f"refused_{action}",
            item_id=None,
            related_id=person_id if known else None,
            actor=caller.actor,
            now=ctx.clock(),
        )
        raise NotFound("person")


def _fresh(ctx: ServerContext, person_id: str) -> tuple[Person, list[Person]]:
    """The person and every other stored person, read inside the write's batch: on Postgres
    under the writer lock, so the checks see what another server committed. NotFound when the
    person is gone."""
    stored = ctx.store.list_persons()
    person = next((p for p in stored if p.person_id == person_id), None)
    if person is None:
        raise NotFound("person")
    return person, [p for p in stored if p.person_id != person_id]


def _updated(person: Person, body: UpdatePersonBody) -> Person:
    """The person with the body's fields set, each text one safe non-empty line and the
    display name cut to TEXT_LIMIT characters. Taking `admin` away marks the person demoted,
    so no sign-in grants it back; granting it clears the mark."""
    given = body.model_fields_set
    fields: dict[str, object] = {}
    if body.display_name is not None:
        fields["display_name"] = _line("display_name", body.display_name)[:TEXT_LIMIT]
    if body.teams is not None:
        fields["teams"] = list(dict.fromkeys(_line("a team", team) for team in body.teams))
    if "org" in given:
        fields["org"] = None if body.org is None else _line("org", body.org)
    if body.admin is not None:
        fields["admin"] = body.admin
        fields["admin_demoted"] = not body.admin
    linked: dict[str, object] = {
        name: None if value is None else _line(name, value)
        for name, value in (("slack_user_id", body.slack_user_id), ("git_email", body.git_email))
        if name in given
    }
    if "slack_user_id" in linked:
        # A Slack id stays linked only while it is the id already stored; any other is a
        # claim, and null clears the id and its link alike.
        stored = person.identities.slack_user_id
        same = stored is not None and linked["slack_user_id"] == stored
        linked["slack_linked_at"] = person.identities.slack_linked_at if same else None
    if linked:
        fields["identities"] = person.identities.replace(**linked)
    return person.replace(**fields)


def _put(ctx: ServerContext, caller: Caller, person: Person, action: Action) -> None:
    """Store the person and audit `action` on them, inside the write's batch."""
    ctx.store.put_person(person, actor=caller.actor)
    audit(
        ctx.store,
        action=action,
        item_id=None,
        related_id=person.person_id,
        actor=caller.actor,
        now=ctx.clock(),
    )


def _update(
    ctx: ServerContext, caller: Caller, body: UpdatePersonBody, *, person_id: str
) -> Person | PersonView:
    """PATCH's handler; see `update`. A refusal raised inside the batch rolls it back."""
    refuse_nul(
        PERSONS_API_TEXT,
        (
            person_id,
            body.display_name,
            *(body.teams or ()),
            body.org,
            body.slack_user_id,
            body.git_email,
        ),
    )
    admin_only = bool(body.model_fields_set & ADMIN_FIELDS)
    _authorise(ctx, caller, person_id, "update_person", admin_only=admin_only)
    _refuse_overlong(ctx, caller, person_id, "update_person", _identifiers(body))
    with ctx.store.batch():
        person, others = _fresh(ctx, person_id)
        new = _updated(person, body)
        cleared: list[Person] = []
        slack_line = new.identities.slack_user_id  # `_updated` ran `_line` on it first
        if caller.admin and body.slack_user_id is not None and slack_line is not None:
            new, cleared = link_slack(new, others, slack_line, now=ctx.clock())
        if body.display_name is not None and name_held(others, normalise_claim(new.display_name)):
            raise ValueError("display name is held by another person")
        try:
            ScopeGraph.from_persons([*others, new])
        except ConfigError:
            # The stored persons already hold the team in another org.
            raise ValueError("a team belongs to one org") from None
        if person.admin and not new.admin and not any(p.admin for p in others):
            raise ValueError("the last admin cannot step down")
        _put(ctx, caller, new, "update_person")
        for other in cleared:
            ctx.store.put_person(other, actor=caller.actor)
            audit(
                ctx.store,
                action="unlink_slack",
                item_id=None,
                related_id=other.person_id,
                actor=caller.actor,
                now=ctx.clock(),
            )
    if (new.teams, new.org) != (person.teams, person.org):
        # Routing runs again when scope membership changes (spec Topic owners).
        context = ctx.ingest_context()
        reroute_open_disputes(ctx.store, context=context, actor=caller.actor)
        reroute_open_questions(ctx.store, context=context, actor=caller.actor)
    return _shown(caller, new)


def _confirm(
    ctx: ServerContext, caller: Caller, body: SpeakerNameBody, *, person_id: str
) -> Person | PersonView:
    """POST's handler; see `confirm_speaker_name`. A refusal leaves the batch with nothing
    written, and is audited after it, outside any batch."""
    refuse_nul(PERSONS_API_TEXT, (person_id, body.name))
    _authorise(ctx, caller, person_id, "confirm_speaker_name", admin_only=False)
    name = _line("name", body.name)
    _refuse_overlong(ctx, caller, person_id, "confirm_speaker_name", [("name", name)])
    wanted = normalise_claim(name)
    with ctx.store.batch():
        person, others = _fresh(ctx, person_id)
        names = person.identities.speaker_names
        if any(normalise_claim(each) == wanted for each in names):
            return _shown(caller, person)  # already linked, in some spelling
        if not caller.admin and name_held(others, wanted):
            refusal = "the speaker name is another person's"
        elif len(names) >= SPEAKER_NAMES_MAX:
            refusal = f"a person has at most {SPEAKER_NAMES_MAX} speaker names"
        else:
            new = person.replace(identities=person.identities.replace(speaker_names=[*names, name]))
            _put(ctx, caller, new, "confirm_speaker_name")
            return _shown(caller, new)
    audit(
        ctx.store,
        action="refused_confirm_speaker_name",
        item_id=None,
        related_id=person_id,
        actor=caller.actor,
        now=ctx.clock(),
    )
    raise ValueError(refusal)


def _unlink(
    ctx: ServerContext, caller: Caller, body: SpeakerNameBody, *, person_id: str
) -> Person | PersonView:
    """DELETE's handler; see `unlink_speaker_name`."""
    refuse_nul(PERSONS_API_TEXT, (person_id, body.name))
    _authorise(ctx, caller, person_id, "unlink_speaker_name", admin_only=False)
    name = _line("name", body.name)
    _refuse_overlong(ctx, caller, person_id, "unlink_speaker_name", [("name", name)])
    wanted = normalise_claim(name)
    with ctx.store.batch():
        person, _ = _fresh(ctx, person_id)
        names = person.identities.speaker_names
        kept = [each for each in names if normalise_claim(each) != wanted]
        if kept == names:
            return _shown(caller, person)  # not linked in any spelling
        new = person.replace(identities=person.identities.replace(speaker_names=kept))
        _put(ctx, caller, new, "unlink_speaker_name")
    return _shown(caller, new)


async def list_persons(request: Request) -> Response:
    """GET /v1/persons: `{"data": [PersonView...]}`, the persons the caller sees (see
    `visible_persons`); a list never holds identities. A read: nothing is audited. It has no
    body, so nothing is awaited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    with caller.acting(ctx.store):
        _humans_only(ctx, caller, "list_persons", None)
        stored = ctx.store.list_persons()
        shown = visible_persons(caller, ScopeGraph.from_persons(stored), stored)
    return envelope([_public(person) for person in shown])


async def get_person(request: Request) -> Response:
    """GET /v1/persons/{person_id}: `{"data": Person}` to the person themself (an agent of
    theirs included) or to an admin, `{"data": PersonView}` to a co-member who sees them, and
    to anyone else exactly what an unknown id gets, 404. A read: nothing is audited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person_id = request.path_params["person_id"]
    with caller.acting(ctx.store):
        refuse_nul(PERSONS_API_TEXT, (person_id,))
        _humans_only(ctx, caller, "get_person", person_id)
        stored = ctx.store.list_persons()
        seen = visible_persons(caller, ScopeGraph.from_persons(stored), stored)
        person = next((p for p in seen if p.person_id == person_id), None)
        if person is None:
            raise NotFound("person")
    return envelope(_shown(caller, person))


async def update(request: Request) -> Response:
    """PATCH /v1/persons/{person_id}: `{"data": <the record as GET shows it>}`.

    `display_name`, `teams`, `org` and `admin` are an admin's to set; `slack_user_id` and
    `git_email` the person's own too. Each text becomes one safe line, and must not be empty;
    the display name is cut to TEXT_LIMIT characters, while an identifier (a team, the org,
    `slack_user_id`, `git_email`) longer than that is refused (400, audited), never cut.
    Taking `admin` away marks the person `admin_demoted`, so a listed email's sign-in does
    not grant it back. A change that would give the person a display name another person
    holds (`name_held`), put one team in two orgs, or leave no admin, as the store holds the
    persons inside the write's batch, is refused with nothing written. A change of teams or
    org routes every open dispute again, at once.

    A person's own `slack_user_id` is a claim: stored, linked only while it is the id already
    linked. An admin's is a link (`link_slack`): refused (400, nothing written) unless it is
    one Slack user id and no other person holds it linked; each other person who only
    claimed it loses the claim, audited `unlink_slack`. Null clears the id and its link. No
    body sets `slack_linked_at` or `notify_email`.
    """
    person_id = request.path_params["person_id"]
    return await run_handler(request, UpdatePersonBody, partial(_update, person_id=person_id))


async def confirm_speaker_name(request: Request) -> Response:
    """POST /v1/persons/{person_id}/speaker-names `{"name"}`: the person themself or an admin
    links the name, as one safe line, unless it is already linked in a spelling that
    normalises alike (then nothing is written). A name longer than TEXT_LIMIT characters is
    refused (400, audited), never cut. A name another stored person holds is refused (400,
    audited) unless an admin confirms it; so is a name beyond SPEAKER_NAMES_MAX, from anyone.
    """
    person_id = request.path_params["person_id"]
    return await run_handler(request, SpeakerNameBody, partial(_confirm, person_id=person_id))


async def unlink_speaker_name(request: Request) -> Response:
    """DELETE /v1/persons/{person_id}/speaker-names `{"name"}`: the person themself or an
    admin unlinks every linked spelling that normalises as the name does; a name not linked
    writes nothing. A name longer than TEXT_LIMIT characters, as no linked name is, is
    refused as the confirmation refuses it."""
    person_id = request.path_params["person_id"]
    return await run_handler(request, SpeakerNameBody, partial(_unlink, person_id=person_id))


def _path_person(
    ctx: ServerContext, caller: Caller, request: Request, action: str
) -> tuple[str, str]:
    """(the path's person id, the caller in person) for an erasure route: the id read raw,
    as every route here reads it, and text holding U+0000 refused first; then anyone but a
    person in person refused `humans_only`, audited `refused_<action>` on the id only when it
    is a stored person's (`_humans_only`'s rule), so no other path text reaches the ids-only
    log."""
    person_id: str = request.path_params["person_id"]
    refuse_nul(PERSONS_API_TEXT, (person_id,))
    stored = ctx.store.get_person(person_id) is not None
    return person_id, _human(ctx, caller, action, person_id if stored else None)


async def erase_person(request: Request) -> Response:
    """POST /v1/persons/{person_id}/forget, body `{}`: `{"data": ErasureReportView}`, the
    person erased (`forget_person_reported`) and the report as the caller's reader may see
    it. The person themself or an admin runs it; anyone else, and an unknown id, answer 404
    alike, audited `refused_forget_person` by core."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person_id, runner = _path_person(ctx, caller, request, "forget_person")
    await json_body(request, EmptyArgs)
    with caller.acting(ctx.store):
        report = forget_person_reported(
            ctx.store,
            person_id,
            runner=runner,
            reader=caller.reader,
            context=ctx.ingest_context(),
            actor=caller.actor,
        )
    return envelope(report)


async def person_erasure(request: Request) -> Response:
    """GET /v1/persons/{person_id}/erasure: `{"data": [MessageLine, ...]}`, each message that
    was addressed to the person, as the caller's reader may see it. An admin's alone, since
    an erased person can no longer sign in; anyone else is audited `refused_erasure_status`
    by core and answered as an unknown id is. A GET has no body, so nothing is awaited."""
    ctx = ctx_of(request)
    caller = resolve_caller(request, ctx=ctx)
    person_id, runner = _path_person(ctx, caller, request, "erasure_status")
    with caller.acting(ctx.store):
        lines = erasure_status(
            ctx.store,
            recipient=person_id,
            person_id=runner,
            reader=caller.reader,
            context=ctx.ingest_context(),
            actor=caller.actor,
        )
    return envelope(lines)


ROUTES: list[RouteSpec] = [
    ("/v1/persons", ["GET"], list_persons),
    ("/v1/persons/{person_id}", ["GET"], get_person),
    ("/v1/persons/{person_id}", ["PATCH"], update),
    ("/v1/persons/{person_id}/speaker-names", ["POST"], confirm_speaker_name),
    ("/v1/persons/{person_id}/speaker-names", ["DELETE"], unlink_speaker_name),
    ("/v1/persons/{person_id}/forget", ["POST"], erase_person),
    ("/v1/persons/{person_id}/erasure", ["GET"], person_erasure),
]
