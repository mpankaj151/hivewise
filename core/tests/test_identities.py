"""An address is proven or absent: a Slack id only once linked, and held linked by one
person; an email only as the issuer verified it, and held by one person in any letter case."""

from datetime import timedelta

import pytest

from hivewise_core.identities import (
    email_address,
    email_key,
    link_slack,
    person_for_slack_user,
    slack_address,
    verified_email,
)
from hivewise_core.records import Identities, Person
from hivewise_core.testing.factories import ALICE_PERSON, BOB_PERSON, T0


def _with(person: Person, **identities: object) -> Person:
    """The person with `identities` laid over their own."""
    return person.replace(identities=person.identities.replace(**identities))


def test_only_a_linked_slack_id_is_an_address() -> None:
    claimed = ALICE_PERSON.replace(identities=Identities(slack_user_id="U1"))
    assert slack_address(claimed) is None
    linked = claimed.replace(identities=Identities(slack_user_id="U1", slack_linked_at=T0))
    assert slack_address(linked) == "U1"
    assert person_for_slack_user([claimed, BOB_PERSON], "U1") is None
    assert person_for_slack_user([linked, BOB_PERSON], "U1") == linked
    # Two persons both linked to one id (built directly, as no link would leave them): no one.
    twice = _with(BOB_PERSON, slack_user_id="U1", slack_linked_at=T0)
    assert person_for_slack_user([linked, twice], "U1") is None

    assert email_address(ALICE_PERSON, [ALICE_PERSON]) is None
    alice = _with(ALICE_PERSON, notify_email="alice@example.test")
    assert email_address(alice, [alice, BOB_PERSON]) == "alice@example.test"
    bob = _with(BOB_PERSON, notify_email="alice@example.test")
    assert email_address(alice, [alice, bob]) is None
    bob = _with(BOB_PERSON, notify_email="Alice@Example.TEST")
    assert email_address(alice, [alice, bob]) is None
    assert email_key("Alice@Example.TEST") == "alice@example.test"


def test_linking_clears_claims_and_refuses_a_second_link() -> None:
    carol = Person(
        person_id="p3",
        display_name="Carol",
        teams=["platform"],
        org="acme",
        identities=Identities(slack_user_id="U1"),
    )
    alice, cleared = link_slack(ALICE_PERSON, [carol, BOB_PERSON], "U1", now=T0)
    assert slack_address(alice) == "U1" and alice.identities.slack_linked_at == T0
    assert [p.person_id for p in cleared] == ["p3"]
    assert cleared[0].identities.slack_user_id is None

    with pytest.raises(ValueError, match="^slack_user_id is linked to another person$"):
        link_slack(BOB_PERSON, [alice], "U1", now=T0)
    for bad in ["U1,U9", "U1 U9", "u1", "", "C0PLATFORM", "U"]:
        with pytest.raises(ValueError, match="^not a Slack user id$"):
            link_slack(BOB_PERSON, [], bad, now=T0)

    # A list stored directly, as no link stores one, is no address and no one's.
    listed = _with(BOB_PERSON, slack_user_id="U1,U9", slack_linked_at=T0)
    assert slack_address(listed) is None
    assert person_for_slack_user([listed], "U1,U9") is None

    # Linking an id already linked keeps its time; a new id is linked now.
    later = T0 + timedelta(days=1)
    assert link_slack(alice, [BOB_PERSON], "U1", now=later)[0].identities.slack_linked_at == T0
    assert link_slack(alice, [], "U2", now=later)[0].identities.slack_linked_at == later


@pytest.mark.parametrize(
    ("email", "verified", "expected"),
    [
        ("alice@example.test", True, "alice@example.test"),
        (" alice@example.test ", True, "alice@example.test"),
        ("alice@example.test", False, None),
        ("alice@example.test", None, None),
        (None, True, None),
        ("alice@example.test\nBcc: x@y.test", True, None),
        ("Alice <alice@example.test>", True, None),
        ("a@b@c.test", True, None),
        ("no-at-sign", True, None),
        ("a" * 250 + "@x.test", True, None),
        # NOTIFY_EMAIL_MAX characters exactly is kept.
        ("a" * 247 + "@x.test", True, "a" * 247 + "@x.test"),
        # An invisible character makes another mailbox than the one it would print as: the
        # address is kept only exactly as the issuer verified it.
        ("alice\u200b@example.test", True, None),
        ("alice@example.test\u202e", True, None),
    ],
)
def test_a_notice_address_is_a_verified_plain_address(
    email: str | None, verified: bool | None, expected: str | None
) -> None:
    assert verified_email(email, verified) == expected
