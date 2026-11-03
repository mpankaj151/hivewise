import pytest
from pydantic import ValidationError
from ulid import ULID

from hivewise_core.memory_store import MemoryStore
from hivewise_core.testing.factories import T0, FakeClock
from hivewise_server.identity import display_name_from, person_for_subject, sign_in
from hivewise_server.oidc import Claims

ROOT = "root@example.test"


def _actions(store: MemoryStore, since: int = 0) -> list[tuple[str, str]]:
    """(action, actor) of every audit event from index `since` on."""
    return [(event.action, event.actor) for event in store.query_audit()[since:]]


def test_sign_in_creates_a_person_once_and_names_admins_from_config(
    store: MemoryStore, clock: FakeClock
) -> None:
    claims = Claims(sub="s1", email=ROOT, email_verified=True, name="Root")
    person = sign_in(store, claims, admin_emails=[ROOT], now=clock())
    ULID.from_str(person.person_id)  # a fresh ULID
    assert (person.display_name, person.identities.oidc_subject, person.admin) == (
        "Root",
        "s1",
        True,
    )
    assert (person.teams, person.org, person.identities.speaker_names) == ([], None, [])
    assert store.list_persons() == [person] and person_for_subject(store, "s1") == person
    pid = person.person_id
    assert _actions(store) == [("put_person", pid), ("sign_in", pid)]
    event = store.query_audit()[-1]
    assert (event.item_id, event.related_id, event.on_behalf_of) == (None, pid, None)

    # A later sign-in changes nothing: the display name stays, and only sign_in is audited.
    seen = len(store.query_audit())
    again = sign_in(
        store, claims.model_copy(update={"name": "Changed"}), admin_emails=[ROOT], now=clock()
    )
    assert again == person and store.list_persons() == [person]
    assert _actions(store, seen) == [("sign_in", pid)]
    assert store.query_audit()[-1].related_id == pid

    # An email that is not listed makes no admin, and listing it later does, once.
    dev = Claims(sub="s2", email="dev@example.test", email_verified=True, name="Dev")
    plain = sign_in(store, dev, admin_emails=[ROOT], now=clock())
    assert not plain.admin and plain.person_id != pid
    assert person_for_subject(store, "s2") == plain
    seen = len(store.query_audit())
    promoted = sign_in(store, dev, admin_emails=[ROOT, "dev@example.test"], now=clock())
    assert promoted == plain.replace(admin=True)
    assert store.get_person(plain.person_id) == promoted
    assert _actions(store, seen) == [("put_person", plain.person_id), ("sign_in", plain.person_id)]
    seen = len(store.query_audit())
    assert sign_in(store, dev, admin_emails=[ROOT, "dev@example.test"], now=clock()) == promoted
    assert _actions(store, seen) == [("sign_in", plain.person_id)]
    # A subject no one signed in with has no person.
    assert person_for_subject(store, "s3") is None


def test_sign_in_never_promotes_a_demoted_admin_again(store: MemoryStore, clock: FakeClock) -> None:
    claims = Claims(sub="s1", email=ROOT, email_verified=True, name="Root")
    person = sign_in(store, claims, admin_emails=[ROOT], now=clock())
    assert (person.admin, person.admin_demoted) == (True, False)
    # An admin demoted them over the admin API; their email is still listed.
    demoted = person.replace(admin=False, admin_demoted=True)
    store.put_person(demoted, actor="admin")
    seen = len(store.query_audit())
    assert sign_in(store, claims, admin_emails=[ROOT], now=clock()) == demoted
    assert store.get_person(person.person_id) == demoted
    assert _actions(store, seen) == [("sign_in", person.person_id)]


def test_an_unverified_listed_email_is_never_admin(store: MemoryStore, clock: FakeClock) -> None:
    unverified = Claims(sub="s1", email=ROOT, email_verified=False, name="Root")
    assert not sign_in(store, unverified, admin_emails=[ROOT], now=clock()).admin
    assert not sign_in(store, unverified, admin_emails=[ROOT], now=clock()).admin
    # email_verified absent from the claims is no verification, on creation or later.
    absent = Claims(sub="s2", email=ROOT, name="Root")
    assert absent.email_verified is None
    created = sign_in(store, absent, admin_emails=[ROOT], now=clock())
    assert not created.admin
    assert not sign_in(store, absent, admin_emails=[ROOT], now=clock()).admin
    stored = store.get_person(created.person_id)
    assert stored is not None and not stored.admin
    # Once the issuer says the email is verified, the listed email makes an admin.
    verified = absent.model_copy(update={"email_verified": True})
    promoted = sign_in(store, verified, admin_emails=[ROOT], now=clock())
    assert promoted.admin and promoted.person_id == created.person_id


def test_display_name_falls_back_in_order_and_is_one_safe_line(store: MemoryStore) -> None:
    full = Claims(sub="s1", name="Alice", preferred_username="alice", email="a@example.test")
    assert display_name_from(full) == "Alice"
    assert display_name_from(full.model_copy(update={"name": None})) == "alice"
    assert (
        display_name_from(full.model_copy(update={"name": None, "preferred_username": None}))
        == "a@example.test"
    )
    assert display_name_from(Claims(sub="s1")) == "s1"

    long = display_name_from(Claims(sub="s1", name="A\nB" * 60))
    assert long == ("A " + "BA " * 59 + "B")[:80] and len(long) == 80

    # A name that is empty or cleans to nothing falls through.
    for name in ("", "\n\t"):
        assert display_name_from(Claims(sub="s1", name=name, preferred_username="alice")) == "alice"
    blank = Claims(sub="s1", name=" ", preferred_username="​", email=None)
    assert display_name_from(blank) == "s1"
    person = sign_in(store, blank, admin_emails=[], now=T0)
    assert person.display_name == "s1" and store.list_persons() == [person]

    # A subject that cleans to nothing is no identity: the claims never validate.
    for sub in ("", " ", "​\n"):
        with pytest.raises(ValidationError):
            Claims(sub=sub)
