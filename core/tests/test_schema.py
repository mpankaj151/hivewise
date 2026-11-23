import re
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from hivewise_core.schema import (
    EXCERPT_MAX,
    ITEM_ID_PATTERN,
    KNOWLEDGE_KINDS,
    SCHEMA_VERSION,
    Approval,
    Author,
    Item,
    Kind,
    Link,
    LinkType,
    QuestionCore,
    QuestionState,
    Scope,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    content_hash,
    item_json_schema,
    new_item_id,
    normalise_claim,
    search_phrases,
    search_tokens,
)
from hivewise_core.testing.factories import make_item

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def core(**overrides: object) -> SignedCore:
    base: dict[str, object] = dict(
        id=new_item_id(),
        schema_version=SCHEMA_VERSION,
        kind=Kind.FACT,
        claim="Deploys happen on Tuesday.",
        topics=["deploys"],
        project=None,
        scope=Scope(kind="team", id="platform"),
        author=Author(person_id="p1", display_name="Alice", harvester_id="h1"),
        valid_from=T0,
        valid_from_explicit=False,
        sources=[
            Source(type="session", link="s://1", excerpt="deploys on tuesday", captured_at=T0)
        ],
        extraction_confidence=0.9,
        approval=Approval(approver="p1", approved_at=T0),
        question=None,
    )
    base.update(overrides)
    return SignedCore(**base)  # type: ignore[arg-type]


def test_new_item_id_is_a_26_char_ulid() -> None:
    a, b = new_item_id(), new_item_id()
    assert len(a) == 26 and a != b
    # The shape every id-checking site shares: 26 Crockford base32 characters, upper case.
    assert re.fullmatch(ITEM_ID_PATTERN, a) and re.fullmatch(ITEM_ID_PATTERN, b)
    lower = "01arz3ndektsv4rrffq69g5fav"
    for bad in (lower, a[:25], a + "0", "I" + a[1:], "L" + a[1:], "O" + a[1:], "U" + a[1:]):
        assert re.fullmatch(ITEM_ID_PATTERN, bad) is None, bad


def test_scope_round_trips_through_string() -> None:
    s = Scope(kind="team", id="platform")
    assert str(s) == "team:platform"
    assert Scope.parse("team:platform") == s


@pytest.mark.parametrize(
    "text",
    [
        "team:platform\n",
        "team: platform",
        "team:platform ",
        "team:pla\x00t",
        "team:pla\u202et",
        "team:\u2028x",
        "team:\tx",
        "team:",
    ],
)
def test_scope_parse_refuses_what_is_not_one_line(text: str) -> None:
    with pytest.raises(ValueError):
        Scope.parse(text)


def test_scope_parse_keeps_an_inner_space_and_case() -> None:
    assert Scope.parse("team:my team") == Scope(kind="team", id="my team")
    assert Scope.parse("org:Acme-1") == Scope(kind="org", id="Acme-1")
    # the model itself still loads what a store already holds
    assert Scope(kind="team", id="platform\n").id == "platform\n"


@pytest.mark.parametrize(
    "variant",
    [
        "deploys happen on tuesday",
        "DEPLOYS HAPPEN ON TUESDAY.",
        "  Deploys   happen on\tTuesday!  ",
        "Deploys happen on Tuesday...",
        "Deploys happen on Tuesday\u00a0.",
    ],
)
def test_normalise_claim_collapses_case_whitespace_and_trailing_punctuation(variant: str) -> None:
    assert normalise_claim(variant) == "deploys happen on tuesday"


def test_normalise_claim_keeps_internal_punctuation() -> None:
    assert normalise_claim("Retention is 30 days, not 90.") == "retention is 30 days, not 90"


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        # Every character that is not a letter, a number or a private-use character separates,
        # as in FTS5's unicode61: hostnames, paths, emails and versions split into their words.
        ("Via deploy.internal.example.com", ["via", "deploy", "internal", "example", "com"]),
        ("Run /usr/local/bin/kb", ["run", "usr", "local", "bin", "kb"]),
        ("Mail alice@example.com.", ["mail", "alice", "example", "com"]),
        ("Python 3.12.1 is pinned", ["python", "3", "12", "1", "is", "pinned"]),
        ('Reach 50% of "hosts"; prints %s', ["reach", "50", "of", "hosts", "prints", "s"]),
        ("Glyph ab\ue000cd here", ["glyph", "ab\ue000cd", "here"]),
        # A Latin letter with one diacritic folds to its ASCII letter, precomposed or
        # combining; normalise_claim's casefold and NFKC run first.
        ("The caf\u00e9 and the cafe\u0301", ["the", "cafe", "and", "the", "cafe"]),
        ("Die Stra\u00dfe, the \ufb01le", ["die", "strasse", "the", "file"]),
        # A letter with two diacritics, and every letter of another script, is kept.
        ("Vi\u1ec7t Nam", ["vi\u1ec7t", "nam"]),
        ("\u043c\u043e\u0439", ["\u043c\u043e\u0439"]),
        ("\u304c\u3063\u3053\u3046", ["\u304c\u3063\u3053\u3046"]),
        ("\u03ac\u03b4\u03b5\u03b9\u03b1", ["\u03ac\u03b4\u03b5\u03b9\u03b1"]),
        ("...", []),
    ],
)
def test_search_tokens_follow_unicode61(text: str, tokens: list[str]) -> None:
    assert search_tokens(text) == tokens


def test_search_phrases_are_each_query_words_tokens() -> None:
    # One phrase per space-separated word of the query, as SQLite quotes each word.
    assert search_phrases('Mail "alice@example.com", 3.12 ...') == [
        ["mail"],
        ["alice", "example", "com"],
        ["3", "12"],
    ]
    assert search_phrases("...") == []


def test_content_hash_depends_on_scope() -> None:
    a = content_hash("Deploys happen on Tuesday.", Scope(kind="team", id="platform"))
    b = content_hash("deploys happen on tuesday", Scope(kind="team", id="platform"))
    c = content_hash("Deploys happen on Tuesday.", Scope(kind="team", id="finance"))
    assert a == b
    assert a != c
    assert len(a) == 64


def test_item_content_hash_is_computed_and_serialised() -> None:
    item = Item(core=core(), status=Status.CANDIDATE)
    assert item.content_hash == content_hash(item.core.claim, item.core.scope)
    assert item.model_dump(mode="json")["content_hash"] == item.content_hash


def test_item_rebuilds_from_its_own_dump() -> None:
    item = make_item()
    assert Item.model_validate(item.model_dump()) == item
    assert Item.model_validate_json(item.model_dump_json()) == item


def test_item_rejects_a_wrong_content_hash_on_input() -> None:
    data = make_item().model_dump()
    data["content_hash"] = "0" * 64
    with pytest.raises(ValidationError):
        Item.model_validate(data)


def test_canonical_json_is_stable_under_key_order_and_whitespace() -> None:
    c = core()
    first = canonical_signed_json(c)
    second = canonical_signed_json(SignedCore.model_validate_json(c.model_dump_json(indent=2)))
    assert first == second
    assert first.startswith(b'{"approval":')


def test_canonical_json_changes_when_a_signed_field_changes() -> None:
    c = core()
    assert canonical_signed_json(c) != canonical_signed_json(c.model_copy(update={"claim": "x"}))


def test_managed_fields_default_and_trust_is_bounded() -> None:
    item = Item(core=core(), status=Status.CANDIDATE)
    assert item.trust == 0.5 and item.links == [] and item.flags == [] and item.ingested_at is None
    with pytest.raises(ValidationError):
        Item(core=core(), status=Status.ACTIVE, trust=1.5)


def test_valid_to_must_not_precede_valid_from() -> None:
    with pytest.raises(ValidationError):
        Item(core=core(), status=Status.SUPERSEDED, valid_to=T0 - timedelta(days=1))
    Item(core=core(), status=Status.SUPERSEDED, valid_to=T0)


def test_item_cannot_supersede_itself() -> None:
    c = core()
    with pytest.raises(ValidationError):
        Item(core=c, status=Status.ACTIVE, links=[Link(type=LinkType.SUPERSEDES, to_id=c.id)])


def test_excerpt_is_capped() -> None:
    with pytest.raises(ValidationError):
        Source(type="session", link="s://1", excerpt="x" * (EXCERPT_MAX + 1), captured_at=T0)


def test_datetimes_must_be_timezone_aware() -> None:
    with pytest.raises(ValidationError):
        core(valid_from=datetime(2026, 10, 1, 9, 0))


def test_question_state_datetimes_must_be_timezone_aware() -> None:
    naive = datetime(2026, 10, 1, 9, 0)
    with pytest.raises(ValidationError):
        QuestionState(escalations=[T0, naive])
    with pytest.raises(ValidationError):
        QuestionState(closed_at=naive)
    state = QuestionState(escalations=[T0], closed_at=T0)
    assert state.escalations == [T0] and state.closed_at == T0
    assert QuestionState().closed_at is None


def test_question_core_required_exactly_for_open_questions() -> None:
    with pytest.raises(ValidationError):
        core(kind=Kind.OPEN_QUESTION)
    with pytest.raises(ValidationError):
        core(question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="slack://t/1"))
    core(
        kind=Kind.OPEN_QUESTION,
        question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="slack://t/1"),
    )


def test_json_schema_names_every_signed_field() -> None:
    schema = item_json_schema()
    assert schema["title"] == "SignedCore"
    assert set(schema["required"]) >= {
        "id",
        "schema_version",
        "kind",
        "claim",
        "topics",
        "scope",
        "author",
        "valid_from",
        "valid_from_explicit",
        "sources",
        "extraction_confidence",
    }


def test_knowledge_kinds_are_every_kind_but_the_question() -> None:
    assert set(Kind) - {Kind.OPEN_QUESTION} == KNOWLEDGE_KINDS
    assert LinkType("answered_by") is LinkType.ANSWERED_BY
