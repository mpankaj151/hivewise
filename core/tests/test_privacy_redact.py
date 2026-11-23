"""Deterministic redaction. Every value in this file is synthetic."""

import random
import re
import string
import time
from collections.abc import Iterator

import pytest

from hivewise_core.errors import RedactionError
from hivewise_core.privacy import redact
from hivewise_core.privacy.redact import (
    _EMAIL,
    _EMAIL_LOCAL,
    RULES,
    _email_matches,
    iban_ok,
    luhn_ok,
    mask,
    redact_line,
    redact_text,
    shannon_entropy,
)
from hivewise_core.privacy.speakers import name_terms
from hivewise_core.schema import new_item_id

SHA = "3031ee38" + "c0ffee12" + "34abcdef" + "5678dead" + "beef9012"  # 40 hex
DIGEST = "9f86d081" * 8  # 64 hex
MAC = "0123456789abcdef" * 4  # synthetic
SEALED = "eyJwIjoicDEifQ." + MAC  # a payload, a dot, the MAC


def assert_stable(text: str) -> None:
    """A second pass over redacted text changes nothing and counts nothing."""
    once = redact_text(text)
    twice = redact_text(once.text)
    assert twice.text == once.text
    assert twice.counts == {}


@pytest.mark.parametrize(
    ("text", "label", "gone"),
    [
        ("ANTHROPIC_API_KEY=sk-ant-api03-" + "a1" * 16, "anthropic-key", "sk-ant-api03-"),
        ("token ghp_" + "Ab1" * 8 + "x", "github-token", "ghp_"),
        ("AKIA" + "Q7Z2" * 4 + " in the logs", "aws-key", "AKIA"),
        ("postgres://admin:hunter22@db.internal/x", "url-credentials", "hunter22"),
        ("mail alice.smith@example.com", "email", "alice.smith"),
        ("call +44 20 7946 0958 today", "phone", "7946"),
        ("host 203.0.113.9", "ipv4", "203.0.113.9"),
        ("IBAN GB82WEST12345698765432", "iban", "GB82WEST"),
        ("card 4111 1111 1111 1111", "card", "4111 1111"),
        ("export X=" + "Zq9" * 10 + "aB3", "assigned-secret", "Zq9Zq9"),
    ],
)
def test_rules_mask_their_shapes(text: str, label: str, gone: str) -> None:
    out = redact_text(text)
    assert gone not in out.text
    assert out.counts.get(label, 0) >= 1


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("peer 198.51.100.42 answered", "ipv4"),  # a dotted quad is never taken as a phone
        ("peer 172.32.0.1 answered", "ipv4"),  # just outside 172.16/12
        ("ring 020 7946 0958.", "phone"),  # a sentence's full stop does not hide it
        ("ring +447946095800 or 07946095800", "phone"),  # unbroken, with a leading + or 0
        ("OPENAI_API_KEY=sk-proj-" + "Fake0" * 5 + "; next", "openai-key"),
        ("card 5555-5555-5555-4444", "card"),
        ("export DB_PASSWORD=hunter22", "assigned-secret"),  # a secret name takes any value
        ("export OPTS=--password=FAKEpass1/x", "assigned-secret"),
        ('{"sha": "' + SHA[:32] + '"}', "assigned-hex"),  # only 40 or 64 hex is a hash
        ("SIGNING_SALT=" + SHA, "assigned-hex"),  # a salt is not a hash name
    ],
)
def test_more_shapes_land_on_their_own_rule(text: str, label: str) -> None:
    out = redact_text(text)
    assert set(out.counts) == {label}


@pytest.mark.parametrize(
    ("text", "label", "gone", "kept"),
    [
        ("paid 4111 1111 1111 1111 12/28", "card", "1111 1111 1111", " 12/28"),
        ("cvv 4111111111111111 123", "card", "4111111111111111", " 123"),
        ("step 3 4111 1111 1111 1111", "card", "4111 1111", "step 3 "),
        ("4111-1111-1111-1111 123", "card", "4111-1111", " 123"),
        ("ref 1234 4111 1111 1111 1111", "card", "4111 1111", "ref 1234 "),
        ("amex 3782 822463 10005", "card", "822463", "amex "),
        ("desk +44 20 7946 0958 1234", "phone", "7946 0958", " 1234"),
        ("IBAN DE19 9999 9999 0000 1234 56 by Friday", "iban", "9999 9999 0000", " by Friday"),
        ("IBAN FR44 9999 9000 010F AKE0 0000 142.", "iban", "010F AKE0", "."),
        ("IBAN GB82 WEST 1234 5698 7654 32", "iban", "WEST 1234", "IBAN "),
        ("IBAN BE84 9990 0001 2345 2026", "iban", "9990 0001", " 2026"),
    ],
)
def test_validated_candidates_find_the_shape_inside(
    text: str, label: str, gone: str, kept: str
) -> None:
    out = redact_text(text)
    assert gone not in out.text
    assert kept in out.text
    assert out.counts == {label: 1}


@pytest.mark.parametrize(
    "text",
    [
        "ext 12 345 678",  # 8 digits is not a phone
        "card 4111 1111 1111 1112",  # fails Luhn
        "released 2026-10-24 at 09:30",
        "export X=short",
        "the ULID-free word abcdefghijklmnopqrstuvwxyzABCDEF has no digit",
    ],
)
def test_lookalikes_are_kept(text: str) -> None:
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    "text",
    [
        "TESTS_PASSED=128/130 on the nightly run",
        "PASSED: tests/test_api.py::test_login",
        "BYPASS_CACHE: enabled-for-ci",
        "COMPASS_HEADING=north-north-west",
        "passport_number: on-file-with-hr",
        "tests pass=3 of 3",
        "Second pass: refactored the parser",
    ],
)
def test_words_that_only_contain_pass_are_kept(text: str) -> None:
    # `pass` names a secret only as its own part of a name (DB_PASS, PGPASS), never inside
    # a word such as PASSED, BYPASS, COMPASS or passport, and never as a bare word.
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("DB_PASS=FAKEdb0000pw", "FAKEdb0000pw"),
        ("REDIS_PASS: FAKEredis00", "FAKEredis00"),
        ("export PGPASS=pgFAKE0000", "pgFAKE0000"),
        ("SMTP_PASS=FAKEmail000", "FAKEmail000"),
        ('{"db_pass": "FAKEdbpass00"}', "FAKEdbpass00"),
        ("MYSQL_PWD=FAKEmysql00", "FAKEmysql00"),
        ("SSHPASS=FAKEssh0000 sshpass -e ssh host", "FAKEssh0000"),
    ],
)
def test_pass_and_pwd_names_mask_their_value(text: str, value: str) -> None:
    out = redact_text(text)
    assert value not in out.text
    assert out.counts == {"assigned-secret": 1}


def test_iban_needs_mod_97() -> None:
    assert "iban" not in redact_text("IBAN GB83WEST12345698765432").counts


@pytest.mark.parametrize(
    "text",
    [
        "epoch 1729764000 and 1729764000123 ms",
        "processed 1500000000 events, wrote 1073741824 bytes",
        "account 123456789012 in arn:aws:iam::123456789012:role/deploy",
        "Order #20261024123 shipped",
        "logged at 2026-10-24 09:30:00 by the worker",
    ],
)
def test_plain_numbers_are_not_phones(text: str) -> None:
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    "text",
    [
        f"Fixed in commit: {SHA}",
        '{"sha": "' + SHA + '", "rev": "' + SHA + '"}',
        f"image: registry.example.com/api@sha256:{DIGEST}",
        f"GIT_COMMIT={SHA}",
        f"GITHUB_SHA={SHA} CI_COMMIT_SHA={SHA}",
        '{"commit_sha": "' + SHA + '", "head_sha": "' + SHA + '", "base_sha": "' + SHA + '"}',
    ],
)
def test_hash_values_named_like_hashes_are_kept(text: str) -> None:
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        (f"WEBHOOK_HASH={DIGEST}", DIGEST),
        (f"ADMIN_PW_HASH={DIGEST}", DIGEST),
        (f"HMAC_SHA256={DIGEST}", DIGEST),
        ('{"hmac_digest": "' + DIGEST + '"}', DIGEST),
        (f"SIGNING_REF={SHA}", SHA),
    ],
)
def test_names_that_only_end_in_a_hash_word_are_masked(text: str, value: str) -> None:
    out = redact_text(text)
    assert value not in out.text
    assert out.counts == {"assigned-hex": 1}
    assert_stable(text)


@pytest.mark.parametrize(
    "text",
    [
        "export NODE_ENV=production",
        "export AWS_REGION=eu-west-1",
        "export PATH=/usr/local/bin:$PATH",
        "export WORKDIR=~/projects/hivewise-2026",
        "export DATABASE_HOST=db.internal.example.com",
    ],
)
def test_plain_exports_are_kept(text: str) -> None:
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    "text",
    [
        "ENG-4821-followup-v2",
        "ubuntu-22.04-x86_64",
        "2026-10-01T12:00:00Z",
        "/Users/priya/projects/hivewise/core/hivewise_core/privacy/redact.py",
        "src/components/v2/UserProfile2024/index.tsx",
        "docs/superpowers/plans/2026-10-24-hivewise-m2a-harvest-loop.md",
        "/opt/homebrew/Cellar/python@3.12/3.12.4 and /tmp/pytest-of-priya/pytest-42",
        "/home/runner/work/acme/acme/build-2026",
        "UserProfile2024Component and base64Encoded2Strings",
    ],
)
def test_ordinary_mixed_tokens_are_not_high_entropy(text: str) -> None:
    out = redact_text(f"see {text} for details")
    assert out.counts == {}


@pytest.mark.parametrize(
    "token",
    [
        # random.Random(11): per shape, the first draw the entropy threshold flags (the
        # threshold alone catches about 80% of these shapes; the exemption hid no draw).
        "acct-billing-CtjfIZ4SOcMz",  # <word>-<word>-<12 base62>
        "ledger_acct_Na1Hedcm_4pMbXDuC",  # <word>_<word>_<8>_<8>
        "L1mH-oOsF-aQfD-PrAJ-71fT",  # five 4-character base62 groups
    ],
)
def test_segmented_random_tokens_are_masked(token: str) -> None:
    text = f"the token {token} leaked"
    out = redact_text(text)
    assert out.text == "the token [REDACTED:high-entropy] leaked"
    assert out.counts == {"high-entropy": 1}
    assert_stable(text)


def test_private_ip_loopback_and_commit_sha_are_kept() -> None:
    text = (
        "dev box 192.168.1.10, vpn 10.0.0.7, docker 172.20.1.1, loopback 127.0.0.1 "
        f"bound to 0.0.0.0; commit {SHA} fixed it and the blob is {DIGEST}."
    )
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


def test_ulid_and_uuid_are_not_high_entropy() -> None:
    ulid = "01HQ7Z2K9MNPRSTVWXYABCDEFG"
    assert shannon_entropy(ulid) >= 4.5  # only the ULID skip keeps it
    uuid = "550e8400-e29b-41d4-a716-446655440000"
    ids = " ".join(new_item_id() for _ in range(20))
    text = f"item {ulid} links {uuid} and {ids}"
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


@pytest.mark.parametrize(
    "token",
    [
        # Drawn with random.Random(7): base62 of 24 and 32, hex of 32, base64 of 40.
        "u8jzPde0IgxLd6GncfBAepfJ",
        "Bd0Kh8oOOL8dKLzdocJ2isAjIhKtJ0Rl",
        "36b3216fdaeeb975729fae923d5a4fd1",
        "jORS/6ilI8ihN5KXSc7Tvo/hBKqFYY/kv5ZJr3J1",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # AWS's documentation example secret
    ],
)
def test_high_entropy_token_is_masked(token: str) -> None:
    out = redact_text(f"the blob {token} came back")
    assert out.text == "the blob [REDACTED:high-entropy] came back"
    assert out.counts == {"high-entropy": 1}


def test_unterminated_private_key_is_masked_to_the_end() -> None:
    text = "key:\n-----BEGIN PRIVATE KEY-----\nFAKEtruncatedBODYline0000\nFAKEmore1111"
    out = redact_text(text)
    assert out.text == "key:\n[REDACTED:private-key-block]"
    assert out.counts == {"private-key-block": 1}


def test_blocklist_is_whole_word_and_case_insensitive() -> None:
    out = redact_text("priya's notes, cc Priyanka and PRIYA", blocklist=["Priya", "", "  "])
    assert out.text == "[REDACTED:blocklist]'s notes, cc Priyanka and [REDACTED:blocklist]"
    assert out.counts == {"blocklist": 2}
    assert redact_text("priya's notes").counts == {}
    literal = redact_text("ping a.b, not axb", blocklist=["a.b"])
    assert literal.text == "ping [REDACTED:blocklist], not axb"


def test_redaction_is_idempotent() -> None:
    text = (
        "export X=" + "Zq9" * 10 + "aB3\n"
        "OPENAI_API_KEY=sk-proj-" + "Fake0" * 5 + "\n"
        '{"password": "correct-horse-battery", "email": "priya@example.org"}\n'
        "curl -H 'Authorization: Bearer abcdef0123456789' https://u:pw1234@api.example.com\n"
        "curl -u admin:FAKEpass9 https://api.example.com\n"
        "Priya paid with 4111 1111 1111 1111 12/28 from DE19 9999 9999 0000 1234 56 at "
        "203.0.113.9; the blob u8jzPde0IgxLd6GncfBAepfJ, call +44 20 7946 0958 1234.\n"
        "-----BEGIN PRIVATE KEY-----\nFAKEtruncatedBODYline0000"
    )
    blocklist = ["Priya", "REDACTED", "secret", "key", "assigned-secret"]
    once = redact_text(text, blocklist=blocklist)
    assert "[REDACTED:assigned-secret]" in once.text and "[REDACTED:openai-key]" in once.text
    assert once.counts["blocklist"] == 1
    twice = redact_text(once.text, blocklist=blocklist)
    assert twice.text == once.text
    assert twice.counts == {}


def test_rule_failure_raises_redaction_error_without_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Exploding:
        def finditer(self, *args: object, **kwargs: object) -> Iterator[re.Match[str]]:
            raise RuntimeError("boom <secret>")

    monkeypatch.setattr(redact, "RULES", (RULES[0]._replace(pattern=Exploding()), *RULES[1:]))
    with pytest.raises(RedactionError) as info:
        redact_text("token <secret> here")
    assert "<secret>" not in str(info.value)
    assert str(info.value) == "redaction failed: RuntimeError"
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_non_text_input_fails_closed() -> None:
    with pytest.raises(RedactionError, match=r"^redaction failed: TypeError$"):
        redact_text(b"bytes are not text")  # type: ignore[arg-type]


def test_prefix_rules_keep_the_name() -> None:
    def text(s: str) -> str:
        return redact_text(s).text

    assert (
        text("Authorization: Bearer abcdef0123456789")
        == "Authorization: Bearer [REDACTED:auth-header]"
    )
    assert (
        text("postgres://admin:hunter22@db.internal/x")
        == "postgres://admin:[REDACTED:url-credentials]@db.internal/x"
    )
    assert (
        text("curl -u admin:FAKEpass9 https://api.example.com")
        == "curl -u admin:[REDACTED:basic-auth] https://api.example.com"
    )
    assert text("curl --user=svc:FAKEpw99 x") == "curl --user=svc:[REDACTED:basic-auth] x"
    assert text("curl -u bob.smith:FAKEpw99 x") == "curl -u bob.smith:[REDACTED:basic-auth] x"
    assert text("docker run -u 1000:1000 img") == "docker run -u 1000:1000 img"
    assert text('API_TOKEN="FakeValue00"') == 'API_TOKEN="[REDACTED:assigned-secret]"'
    assert text("digest: 0123456789abcdef0123456789abcdef") == "digest: [REDACTED:assigned-hex]"


def test_basic_auth_username_may_be_an_email() -> None:
    text = "curl -u alice@example.com:FAKEapiToken42 https://acme.example.com/rest/api/3/myself"
    out = redact_text(text)
    assert out.text == (
        "curl -u [REDACTED:email]:[REDACTED:basic-auth] https://acme.example.com/rest/api/3/myself"
    )
    assert out.counts == {"basic-auth": 1, "email": 1}
    assert_stable(text)


def test_helpers() -> None:
    assert mask("email") == "[REDACTED:email]"
    assert luhn_ok("4111111111111111") and luhn_ok("5555555555554444")
    assert not luhn_ok("4111111111111112") and not luhn_ok("") and not luhn_ok("4111 1111")
    assert iban_ok("GB82WEST12345698765432") and iban_ok("GB82 WEST 1234 5698 7654 32")
    assert not iban_ok("GB83WEST12345698765432") and not iban_ok("GB82WEST!")
    assert shannon_entropy("") == 0.0 and shannon_entropy("aaaa") == 0.0
    assert shannon_entropy("ab") == 1.0


def test_rules_are_ordered_and_labelled() -> None:
    assert [rule.label for rule in RULES] == [
        "tavily-key",
        "context7-key",
        "anthropic-key",
        "openai-key",
        "github-fine-pat",
        "github-token",
        "npm-token",
        "slack-token",
        "google-key",
        "aws-key",
        "stripe-key",
        "stripe-webhook-secret",
        "slack-webhook",
        "huggingface-token",
        "gitlab-pat",
        "pypi-token",
        "auth-header",
        "bearer",
        "url-credentials",
        "basic-auth",
        "jwt",
        "sealed-mac",
        "private-key-block",
        "assigned-secret",
        "assigned-hex",
        "email",
        "phone",
        "ipv4",
        "iban",
        "card",
        "high-entropy",
    ]
    prefixed = {rule.label for rule in RULES if rule.keep_prefix}
    assert prefixed == {
        "auth-header",
        "url-credentials",
        "basic-auth",
        "assigned-secret",
        "assigned-hex",
    }


def test_a_sealed_values_mac_is_masked() -> None:
    out = redact_text(f"my link code is {SEALED} thanks")
    leaked = MAC in out.text
    assert not leaked
    assert out.counts["sealed-mac"] == 1
    assert redact_text(out.text).text == out.text  # idempotent


def test_a_sealed_value_glued_to_more_hex_is_still_masked() -> None:
    out = redact_text(f"x.{MAC}abc")
    leaked = MAC in out.text
    assert not leaked


def test_a_named_digest_is_still_readable() -> None:
    text = f"commit: {MAC}"
    assert redact_text(text).text == text  # no dot before it


def test_sealed_mac_is_linear_on_hostile_input() -> None:
    # The rule's own pattern alone, never redact_text.
    rule = next(r for r in RULES if r.label == "sealed-mac")
    text = ("." + "a" * 63) * 1600  # ~100k characters, no match
    started = time.monotonic()
    assert rule.pattern.search(text) is None
    assert time.monotonic() - started < 1.0


EMAIL_CASES = [
    "mail alice.smith@example.com",  # the module's own first case
    '{"password": "correct-horse-battery", "email": "priya@example.org"}\n',
    "curl -u bob@example.com:hunter2 https://acme.example.com/rest/api/3/myself",
    "| Platform | priya.fake@example.org |\n| Data | n.okafor@example.net |",  # planted.jsonl
    "Send the invoice to j.doe+billing@example.net before Friday.",  # planted.jsonl
    "a@b.com-x@y.com",  # glued: both are matched
    "a@b.co@c.de",  # the second @ has no local part left
    "aa@bb.cc@dd.ee.ff@gg.hh",
    "x@y",
    "@@a.bc",
    "a@@b.cd",
    "a@b.c",
    "a@b..com",
    "a@-b.com.",
    "a@b.cd.ef-gh.ij",
    "\u00e9@b.com x@\u00e9.com",
]


def test_the_email_walk_rests_on_the_pattern_as_written() -> None:
    # `_email_matches` gives finditer's matches only while "@" is in neither character
    # class, the local-part set is the pattern's own class, and no flag is set.
    assert "@" not in _EMAIL_LOCAL
    assert frozenset(string.ascii_letters + string.digits + "._%+-") == _EMAIL_LOCAL
    assert _EMAIL.pattern.pattern == r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    assert _EMAIL.pattern.flags == re.UNICODE


def test_email_matches_are_the_patterns_own() -> None:
    rule = next(r for r in RULES if r.label == "email")
    rng = random.Random(7)
    # The Kelvin sign and the long s match [A-Za-z] only under IGNORECASE, and the
    # Arabic-Indic one matches only \d: the pattern uses neither, so all three are outside.
    alphabet = [*"ab.@-_%+1 Z\n\u00e9[:", "@@", "\u212a", "\u017f", "\u0661"]
    drawn = ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60))) for _ in range(2000)]
    for text in [*EMAIL_CASES, *drawn]:
        found = [m.span() for m in _email_matches(text)]
        assert found == [m.span() for m in rule.pattern.finditer(text)], text


def test_glued_addresses_are_both_masked() -> None:
    out = redact_text("a@b.com-x@y.com")
    assert out.text == "[REDACTED:email][REDACTED:email]"
    assert out.counts == {"email": 2}


def test_redact_text_is_linear_on_a_run_with_no_at() -> None:
    # 7.5 s before the email rule walked the @s, 0.05 s after (measured 2026-11-22).
    def seconds(text: str) -> float:
        started = time.monotonic()
        assert redact_text(text).text == text
        return time.monotonic() - started

    text = ("." + "a" * 63) * 1600  # ~100k characters, no match
    once = seconds(text)
    assert once < 1.0
    # Four times the length: linear takes about 4x, quadratic 16x; 10x plus 0.1 s is slack.
    assert seconds(text * 4) < 10 * once + 0.1


def test_redact_line_is_the_one_reason_rule() -> None:
    planted = "AKIA" + "Q7Z2" * 4
    assert redact_line(None, blocklist=[]) is None
    assert redact_line("  \n", blocklist=[]) is None
    # Each leak check runs before the equality, so no failure message can print the secret.
    masked = redact_line(f"lost laptop {planted}", blocklist=[])
    leaked = masked is not None and planted in masked
    assert not leaked
    assert masked == "lost laptop [REDACTED:aws-key]"
    assert redact_line("a\nb", blocklist=[]) == "a b"
    blocked = redact_line("left at Priya's\tdesk", blocklist=["Priya"])
    leaked = blocked is not None and "priya" in blocked.lower()
    assert not leaked
    assert blocked == "left at [REDACTED:blocklist]'s desk"


def test_names_are_masked_whole_word_in_any_case() -> None:
    names = ["Priya Shah", "Priya", "Shah", "May"]
    out = redact_text("Priya said we may ship in May; Shah agreed. priya", names=names)
    assert out.text == (
        "[REDACTED:name] said we [REDACTED:name] ship in [REDACTED:name]; "
        "[REDACTED:name] agreed. [REDACTED:name]"
    )
    assert out.counts["name"] == 5
    assert (
        redact_text("PRIYA and @priya and SHAH", names=names).text
        == "[REDACTED:name] and @[REDACTED:name] and [REDACTED:name]"
    )
    kept = "Shahid mayor dismay priyanka"
    assert redact_text(kept, names=names).text == kept  # whole word, in any case
    # The longest name first: one mask, not two.
    assert redact_text("Priya Shah agreed", names=names).text == "[REDACTED:name] agreed"
    assert redact_text("Shahid agreed", names=names).text == "Shahid agreed"
    text = "Priya said hello"
    assert redact_text(text).text == text
    assert redact_text(text, names=[" ", ""]).text == text
    # NFC both ways: a decomposed name masks composed text and the other way round.
    decomposed, composed = "Jose\u0301 Diaz", "Jos\u00e9 Diaz"
    assert (
        redact_text("Thanks Jose\u0301.", names=name_terms([composed])).text
        == "Thanks [REDACTED:name]."
    )
    assert (
        redact_text("Thanks Jos\u00e9.", names=name_terms([decomposed])).text
        == "Thanks [REDACTED:name]."
    )
    # A bare "Shah" from "Last, First", and every apostrophe.
    mixed = "Shah agreed; thanks Jose\u0301 and O\u2019Brien, O\u02bcBrien"
    terms = name_terms(["Shah, Priya", "Jos\u00e9 Diaz", "Sean O'Brien"])
    assert redact_text(mixed, names=terms).text == (
        "[REDACTED:name] agreed; thanks [REDACTED:name] and [REDACTED:name], [REDACTED:name]"
    )


def test_the_name_rule_runs_after_the_rules_and_before_the_blocklist() -> None:
    out = redact_text("Priya sent priya@example.com to Carol", names=["Priya"], blocklist=["Carol"])
    leaked = "priya" in out.text.lower() or "carol" in out.text.lower()
    assert not leaked
    assert out.text == "[REDACTED:name] sent [REDACTED:email] to [REDACTED:blocklist]"
    assert out.counts == {"email": 1, "name": 1, "blocklist": 1}
    # A name that is also on the blocklist is masked as a name.
    assert redact_text("Priya", names=["Priya"], blocklist=["Priya"]).counts == {"name": 1}
    # With no names, the text keeps its normal form; with one, it is put in NFC.
    decomposed = "Jose\u0301"
    assert redact_text(decomposed).text == decomposed
    assert redact_text(decomposed, names=["Zed"]).text == "Jos\u00e9"
    # Never NFKC: a full-width letter stays full width.
    assert redact_text("\uff33\uff12", names=["Zed"]).text == "\uff33\uff12"
    assert_stable_with_names("Priya and Shah", ["Priya", "Shah"])


def assert_stable_with_names(text: str, names: list[str]) -> None:
    once = redact_text(text, names=names)
    twice = redact_text(once.text, names=names)
    assert twice.text == once.text
    assert twice.counts == {}


@pytest.mark.parametrize(
    "body",
    [
        "db_password_s1: Hunter2Hunter2 then curl -u s1:pw and redis://s1:Hunter2x@host",
        "that's 3 days",
        "s3://bucket",
        "-s 10",
    ],
)
def test_the_round_five_cases_are_unchanged_by_nfc(body: str) -> None:
    with_names = redact_text(body, names=["Zed Quill"])
    without = redact_text(body)
    leaked = "Hunter2" in with_names.text or "Hunter2" in without.text
    assert not leaked
    same = with_names == without
    assert same
