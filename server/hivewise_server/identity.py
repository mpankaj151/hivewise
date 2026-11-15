"""Sign-in: a verified OIDC assertion becomes the person's Person record.

Sign-in creates, never edits. A subject with no person gets one; a later sign-in changes
nothing but `admin`, set when the claims name a verified email `[server] admin_emails` has
newly listed, unless an admin demoted the person (`admin_demoted`): a demotion sticks while
the email stays listed. Teams, org, display name and other identities change only through
the admin API.

A display name is unique at creation: one another stored person holds, as a display name or
a confirmed speaker name, is disambiguated by the new person's id. A name tombstone is keyed
under the normalised display name (spec Erasure > Keyed hashes), so one person's forgotten
claim never blocks a namesake's copy of it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from hivewise_core.ingest_context import audit
from hivewise_core.records import Identities, Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import new_item_id, normalise_claim
from hivewise_core.store import Store
from hivewise_server.oidc import Claims

DISPLAY_NAME_LIMIT = 80


def person_for_subject(store: Store, sub: str) -> Person | None:
    """The person whose OIDC subject is `sub`, if one signed in before."""
    return next((p for p in store.list_persons() if p.identities.oidc_subject == sub), None)


def display_name_from(claims: Claims) -> str:
    """The first of name, preferred_username, email and sub still non-empty once made one
    safe line of at most DISPLAY_NAME_LIMIT characters.

    A value that is empty or cleans to nothing falls through; Claims keeps sub non-empty.
    """
    for value in (claims.name, claims.preferred_username, claims.email):
        line = one_line_safe(value or "", limit=DISPLAY_NAME_LIMIT)
        if line:
            return line
    return one_line_safe(claims.sub, limit=DISPLAY_NAME_LIMIT)


def name_held(persons: Sequence[Person], normalised: str) -> bool:
    """Whether any of `persons` holds the normalised name `normalised` as a display name or
    a confirmed speaker name, each normalised as the push binding compares them."""
    return any(
        normalise_claim(held) == normalised
        for person in persons
        for held in (person.display_name, *person.identities.speaker_names)
    )


def unique_display_name(name: str, person_id: str, others: Sequence[Person]) -> str:
    """`name` when none of `others` holds it; else the name cut and suffixed with the last
    six characters of `person_id`, or the whole id when that is held too. The result is
    never longer than DISPLAY_NAME_LIMIT characters."""
    if not name_held(others, normalise_claim(name)):
        return name
    short = f"{one_line_safe(name, limit=DISPLAY_NAME_LIMIT - 9)} ({person_id[-6:]})"
    if not name_held(others, normalise_claim(short)):
        return short
    return f"{one_line_safe(name, limit=DISPLAY_NAME_LIMIT - 29)} ({person_id})"


def sign_in(store: Store, claims: Claims, *, admin_emails: Sequence[str], now: datetime) -> Person:
    """The stored person for the claims' subject, created on first sign-in; audited `sign_in`.

    Only a listed email the issuer says is verified makes an admin, at creation or later;
    later, never a person an admin demoted. A new person's display name is made unique
    among the stored persons (`unique_display_name`). One batch holds the lookups and the
    writes, so on Postgres the writer lock keeps two servers from creating two persons for one
    subject, or two namesakes under one display name.
    """
    listed = claims.email_verified is True and claims.email in admin_emails
    with store.batch():
        person = person_for_subject(store, claims.sub)
        if person is None:
            person_id = new_item_id()
            person = Person.build(
                person_id=person_id,
                display_name=unique_display_name(
                    display_name_from(claims), person_id, store.list_persons()
                ),
                identities=Identities(oidc_subject=claims.sub),
                admin=listed,
            )
            store.put_person(person, actor=person_id)
        elif listed and not person.admin and not person.admin_demoted:
            person = person.replace(admin=True)
            store.put_person(person, actor=person.person_id)
        audit(
            store,
            action="sign_in",
            item_id=None,
            related_id=person.person_id,
            actor=person.person_id,
            now=now,
        )
    return person
