"""Persons over HTTP: who a caller sees, and the admin API, the only path by which a person's
teams, org, admin flag, display name and linked identities change after sign-in (spec Identity
and scopes > People).

Every handler resolves its caller, then reads its body (its only await), then runs its store
calls inside the caller's one acting block. A bot neither reads nor administers persons: it is
refused `humans_only` on every route here. A person-bound agent token or an on-behalf-of caller
reads as its person but administers nothing: like any caller without the authority, it is
answered as an unknown id is, and audited. Text holding U+0000, the path's id included, is
refused before any store call. Sign-in alone sets `oidc_subject`; nothing here edits it.

A speaker name is linked only by a confirmation that names it, never by matching an item's
author. One another stored person holds, as a display name or a confirmed speaker name, is
that person's (the push binding refuses it to anyone else), so only an admin confirms it.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator
from starlette.requests import Request
from starlette.responses import Response

from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.errors import ConfigError, NotFound
from hivewise_core.ingest_context import audit
from hivewise_core.records import Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import normalise_claim
from hivewise_core.scopes import ScopeGraph
from hivewise_server.context import ServerContext
from hivewise_server.handlers import refuse_nul
from hivewise_server.identity import DISPLAY_NAME_LIMIT
from hivewise_server.principals import Caller, forbid, resolve_caller
from hivewise_server.routes import RouteSpec, ctx_of, envelope, run_handler

# What a refusal of text holding U+0000 names, on every persons route.
PERSONS_API_TEXT = "persons API text"
# The fields only an admin sets; a person also links their own Slack and git identities.
ADMIN_FIELDS = frozenset({"display_name", "teams", "org", "admin"})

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


def _line(what: str, text: str, *, limit: int | None = None) -> str:
    """`text` as one safe line; ValueError(`<what> is empty`) when nothing is left."""
    line = one_line_safe(text, limit=limit)
    if not line:
        raise ValueError(f"{what} is empty")
    return line


def _humans_only(ctx: ServerContext, caller: Caller, action: Action, person_id: str | None) -> None:
    """Refuse a bot `humans_only`, audited `refused_<action>` on the person's id when it is a
    stored person's, so no other path text reaches the ids-only log."""
    if caller.is_bot:
        stored = person_id is not None and ctx.store.get_person(person_id) is not None
        forbid(ctx, caller, "humans_only", action=action, related_id=person_id if stored else None)


def _administered(
    ctx: ServerContext, caller: Caller, person_id: str, action: Action, *, admin_only: bool
) -> Person:
    """The stored person the caller may change: an admin may change anyone, and the person in
    person themself unless `admin_only`. Anyone else, and an unknown id, are NotFound alike,
    audited `refused_<action>` (on the id only when it is a stored person's)."""
    _humans_only(ctx, caller, action, person_id)
    person = ctx.store.get_person(person_id)
    authorised = caller.is_human and (
        caller.admin or (not admin_only and caller.person_id == person_id)
    )
    if person is None or not authorised:
        audit(
            ctx.store,
            action=f"refused_{action}",
            item_id=None,
            related_id=None if person is None else person_id,
            actor=caller.actor,
            now=ctx.clock(),
        )
        raise NotFound("person")
    return person


def _updated(person: Person, body: UpdatePersonBody) -> Person:
    """The person with the body's fields set, each text one safe non-empty line."""
    given = body.model_fields_set
    fields: dict[str, object] = {}
    if body.display_name is not None:
        fields["display_name"] = _line("display_name", body.display_name, limit=DISPLAY_NAME_LIMIT)
    if body.teams is not None:
        fields["teams"] = list(dict.fromkeys(_line("a team", team) for team in body.teams))
    if "org" in given:
        fields["org"] = None if body.org is None else _line("org", body.org)
    if body.admin is not None:
        fields["admin"] = body.admin
    linked = {
        name: None if value is None else _line(name, value)
        for name, value in (("slack_user_id", body.slack_user_id), ("git_email", body.git_email))
        if name in given
    }
    if linked:
        fields["identities"] = person.identities.replace(**linked)
    return person.replace(**fields)


def _write(ctx: ServerContext, caller: Caller, person: Person, action: Action) -> None:
    """Store the person and audit `action` on them, in one batch."""
    with ctx.store.batch():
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
    """PATCH's handler; see `update`."""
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
    person = _administered(ctx, caller, person_id, "update_person", admin_only=admin_only)
    new = _updated(person, body)
    others = [p for p in ctx.store.list_persons() if p.person_id != person_id]
    try:
        ScopeGraph.from_persons([*others, new])
    except ConfigError:
        # The stored persons already hold the team in another org.
        raise ValueError("a team belongs to one org") from None
    if person.admin and not new.admin and not any(p.admin for p in others):
        raise ValueError("the last admin cannot step down")
    _write(ctx, caller, new, "update_person")
    if (new.teams, new.org) != (person.teams, person.org):
        # Routing runs again when scope membership changes (spec Topic owners).
        reroute_open_disputes(ctx.store, context=ctx.ingest_context(), actor=caller.actor)
    return _shown(caller, new)


def _holds(persons: Sequence[Person], name: str) -> bool:
    """Whether any of `persons` holds `name`, normalised as the push binding compares it, as
    a display name or a confirmed speaker name."""
    wanted = normalise_claim(name)
    return any(
        normalise_claim(held) == wanted
        for person in persons
        for held in (person.display_name, *person.identities.speaker_names)
    )


def _confirm(
    ctx: ServerContext, caller: Caller, body: SpeakerNameBody, *, person_id: str
) -> Person | PersonView:
    """POST's handler; see `confirm_speaker_name`."""
    refuse_nul(PERSONS_API_TEXT, (person_id, body.name))
    person = _administered(ctx, caller, person_id, "confirm_speaker_name", admin_only=False)
    name = _line("name", body.name)
    names = person.identities.speaker_names
    if name in names:
        return _shown(caller, person)
    others = [p for p in ctx.store.list_persons() if p.person_id != person_id]
    if not caller.admin and _holds(others, name):
        audit(
            ctx.store,
            action="refused_confirm_speaker_name",
            item_id=None,
            related_id=person_id,
            actor=caller.actor,
            now=ctx.clock(),
        )
        raise ValueError("the speaker name is another person's")
    new = person.replace(identities=person.identities.replace(speaker_names=[*names, name]))
    _write(ctx, caller, new, "confirm_speaker_name")
    return _shown(caller, new)


def _unlink(
    ctx: ServerContext, caller: Caller, body: SpeakerNameBody, *, person_id: str
) -> Person | PersonView:
    """DELETE's handler; see `unlink_speaker_name`."""
    refuse_nul(PERSONS_API_TEXT, (person_id, body.name))
    person = _administered(ctx, caller, person_id, "unlink_speaker_name", admin_only=False)
    name = _line("name", body.name)
    names = person.identities.speaker_names
    if name not in names:
        return _shown(caller, person)
    kept = [each for each in names if each != name]
    new = person.replace(identities=person.identities.replace(speaker_names=kept))
    _write(ctx, caller, new, "unlink_speaker_name")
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
    `git_email` the person's own too. Each text becomes one safe line, and must not be empty:
    a display name is cut to sign-in's limit, and teams and org are identifiers. A change that
    would put one team in two orgs, or leave no admin, is refused with nothing written. A
    change of teams or org routes every open dispute again, at once.
    """
    person_id = request.path_params["person_id"]
    return await run_handler(request, UpdatePersonBody, partial(_update, person_id=person_id))


async def confirm_speaker_name(request: Request) -> Response:
    """POST /v1/persons/{person_id}/speaker-names `{"name"}`: the person themself or an admin
    links the name, as one safe line, unless it is already linked (then nothing is written).
    A name another stored person holds is refused (400, audited) unless an admin confirms it.
    """
    person_id = request.path_params["person_id"]
    return await run_handler(request, SpeakerNameBody, partial(_confirm, person_id=person_id))


async def unlink_speaker_name(request: Request) -> Response:
    """DELETE /v1/persons/{person_id}/speaker-names `{"name"}`: the person themself or an
    admin unlinks the name; one not linked writes nothing."""
    person_id = request.path_params["person_id"]
    return await run_handler(request, SpeakerNameBody, partial(_unlink, person_id=person_id))


ROUTES: list[RouteSpec] = [
    ("/v1/persons", ["GET"], list_persons),
    ("/v1/persons/{person_id}", ["GET"], get_person),
    ("/v1/persons/{person_id}", ["PATCH"], update),
    ("/v1/persons/{person_id}/speaker-names", ["POST"], confirm_speaker_name),
    ("/v1/persons/{person_id}/speaker-names", ["DELETE"], unlink_speaker_name),
]
