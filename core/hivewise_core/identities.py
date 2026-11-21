"""A person's proven addresses: the Slack id an admin linked, and the email the issuer
verified (spec Identity and scopes > People; Architecture > Notifier).

A `slack_user_id` a person sets on their own record is a claim and proves nothing. It is an
address only once linked (`slack_linked_at`), and only while it is one Slack user id in
full, so no list of ids ever reaches Slack. A linked id is one person's: linking it clears
it where others only claim it, and is refused where another holds it linked. An email is an
address only as the issuer verified it at sign-in, and only while no other person holds the
same mailbox in any letter case.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from email.headerregistry import Address

from hivewise_core.records import Person
from hivewise_core.sanitize import one_line_safe

# The longest notice address kept (RFC 5321's path limit).
NOTIFY_EMAIL_MAX = 254
# One Slack user id, matched in full: a comma, a space or a lower-case letter is never part
# of one, so a value holding two ids is none.
SLACK_USER_ID = r"^[UW][A-Z0-9]{1,20}$"
# One plain address: one `@`, and no space, angle bracket, list separator, quote or other
# character that would make a header hold more than one address or a display name.
_PLAIN_EMAIL = r'^[^@\s<>,;:"\\()\[\]]+@[^@\s<>,;:"\\()\[\]]+$'


def _is_slack_user_id(value: str) -> bool:
    return re.fullmatch(SLACK_USER_ID, value) is not None


def slack_address(person: Person) -> str | None:
    """The person's Slack id when it is linked and one Slack user id; else None."""
    identities = person.identities
    user = identities.slack_user_id
    if identities.slack_linked_at is None or user is None or not _is_slack_user_id(user):
        return None
    return user


def email_key(address: str) -> str:
    """The mailbox an address names: two addresses are one when their keys are equal."""
    return address.casefold()


def email_address(person: Person, persons: Sequence[Person]) -> str | None:
    """The person's notice email; None when they hold none, or when another of `persons`
    (a different person id) holds one with the same `email_key`."""
    address = person.identities.notify_email
    if address is None:
        return None
    key = email_key(address)
    for other in persons:
        held = other.identities.notify_email
        if other.person_id != person.person_id and held is not None and email_key(held) == key:
            return None
    return address


def person_for_slack_user(persons: Sequence[Person], slack_user_id: str) -> Person | None:
    """The one person of `persons` whose `slack_address` is the id; None when none is, or
    more than one."""
    matched = [person for person in persons if slack_address(person) == slack_user_id]
    return matched[0] if len(matched) == 1 else None


def link_slack(
    person: Person, others: Sequence[Person], slack_user_id: str, *, now: datetime
) -> tuple[Person, list[Person]]:
    """The person with the id linked, and each of `others` that only claimed it, cleared.

    Pure: the caller stores what it returns. The link keeps its stored time when the person
    already holds the id linked; else it is linked `now`. ValueError("not a Slack user id")
    unless the id is one in full; ValueError("slack_user_id is linked to another person")
    when one of `others` holds it linked.
    """
    if not _is_slack_user_id(slack_user_id):
        raise ValueError("not a Slack user id")
    if any(slack_address(other) == slack_user_id for other in others):
        raise ValueError("slack_user_id is linked to another person")
    identities = person.identities
    linked_at = identities.slack_linked_at if slack_address(person) == slack_user_id else now
    linked = person.replace(
        identities=identities.replace(slack_user_id=slack_user_id, slack_linked_at=linked_at)
    )
    cleared = [
        other.replace(identities=other.identities.replace(slack_user_id=None, slack_linked_at=None))
        for other in others
        if other.identities.slack_user_id == slack_user_id
    ]
    return linked, cleared


def verified_email(email: str | None, verified: bool | None) -> str | None:
    """The email as a notice address: only when the issuer says it is verified, and only
    when it is one plain address of at most NOTIFY_EMAIL_MAX characters, unchanged by being
    made one safe line but for its outer spaces. Else None."""
    if verified is not True or email is None:
        return None
    line = one_line_safe(email)
    if line != email.strip() or len(line) > NOTIFY_EMAIL_MAX:
        return None
    return line if re.fullmatch(_PLAIN_EMAIL, line) else None


def header_address(address: str) -> bool:
    """Whether `address` is one plain address (`verified_email`) that an email header
    carries as it is: it holds no encoded word (`=?`), which the header parser would
    decode, and that parser reads it as the same address."""
    if verified_email(address, True) != address or "=?" in address:
        return False
    try:
        return Address(addr_spec=address).addr_spec == address
    except Exception:  # the parser's refusal, of whatever type: no such address
        return False
