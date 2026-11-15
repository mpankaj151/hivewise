"""Display names unique at sign-in: a namesake is created under a distinct display name, so
one person's name tombstone never blocks another's copy of a claim (spec Erasure > Keyed
hashes keys a stone under the normalised display name)."""

from hivewise_core.records import Identities, Person, author_keys
from hivewise_core.schema import Author, new_item_id, normalise_claim
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_server.identity import DISPLAY_NAME_LIMIT, sign_in
from hivewise_server.oidc import Claims


def _alex(store: Store) -> Person:
    """Alex Kim, stored, with the confirmed speaker name "A. Kim"."""
    alex = Person(
        person_id=new_item_id(),
        display_name="Alex Kim",
        identities=Identities(oidc_subject="sub-a", speaker_names=["A. Kim"]),
    )
    store.put_person(alex, actor="test")
    return alex


def _sign_in(store: Store, clock: FakeClock, sub: str, name: str) -> Person:
    return sign_in(store, Claims(sub=sub, name=name), admin_emails=[], now=clock())


def test_a_namesake_is_created_with_a_distinct_display_name(store: Store, clock: FakeClock) -> None:
    alex = _alex(store)
    namesake = _sign_in(store, clock, "sub-b", "alex  KIM")
    assert normalise_claim(namesake.display_name) != normalise_claim(alex.display_name)
    assert namesake.display_name == f"alex KIM ({namesake.person_id[-6:]})"
    assert len(namesake.display_name) <= DISPLAY_NAME_LIMIT
    assert store.get_person(namesake.person_id) == namesake
    assert store.get_person(alex.person_id) == alex  # the holder is untouched

    # A name held as Alex's confirmed speaker name is disambiguated alike.
    speaker = _sign_in(store, clock, "sub-c", "a. kim")
    assert speaker.display_name == f"a. kim ({speaker.person_id[-6:]})"

    # A fresh name is kept verbatim.
    assert _sign_in(store, clock, "sub-d", "Blair Lee").display_name == "Blair Lee"

    # An 80-character held name is cut so the disambiguated one stays within 80.
    long = "Q" * DISPLAY_NAME_LIMIT
    store.put_person(Person(person_id=new_item_id(), display_name=long), actor="test")
    cut = _sign_in(store, clock, "sub-e", "q" * (DISPLAY_NAME_LIMIT + 10))
    assert cut.display_name == "q" * (DISPLAY_NAME_LIMIT - 9) + f" ({cut.person_id[-6:]})"
    assert len(cut.display_name) == DISPLAY_NAME_LIMIT

    # A later sign-in changes nothing: the namesake keeps the display name it was given.
    assert _sign_in(store, clock, "sub-b", "alex  KIM") == namesake
    assert store.get_person(namesake.person_id) == namesake


def test_namesakes_share_no_tombstone_key(store: Store, clock: FakeClock) -> None:
    alex = _alex(store)
    namesake = _sign_in(store, clock, "sub-b", "alex  KIM")
    alexs = author_keys(
        Author(person_id=alex.person_id, display_name=alex.display_name, harvester_id="h")
    )
    namesakes = author_keys(
        Author(person_id=namesake.person_id, display_name=namesake.display_name, harvester_id="h")
    )
    assert set(alexs) & set(namesakes) == set()
