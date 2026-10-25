"""Deterministic redaction. Every value in this file is synthetic."""

import pytest

from hivewise_core.errors import RedactionError
from hivewise_core.privacy import redact
from hivewise_core.privacy.redact import (
    RULES,
    iban_ok,
    luhn_ok,
    mask,
    redact_text,
    shannon_entropy,
)
from hivewise_core.schema import new_item_id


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
        ("OPENAI_API_KEY=sk-proj-" + "Fake0" * 5 + "; next", "openai-key"),
        ("card 5555-5555-5555-4444", "card"),
    ],
)
def test_more_shapes_land_on_their_own_rule(text: str, label: str) -> None:
    assert redact_text(text).counts == {label: 1}


@pytest.mark.parametrize(
    "text",
    [
        "ext 12 345 678",  # 8 digits is not a phone
        "card 4111 1111 1111 1112",  # fails Luhn
        "IBAN GB83WEST12345698765432",  # fails mod 97
        "released 2026-10-24 at 09:30",
        "export X=short",
        "the ULID-free word abcdefghijklmnopqrstuvwxyzABCDEF has no digit",
    ],
)
def test_lookalikes_are_kept(text: str) -> None:
    out = redact_text(text)
    assert out.text == text
    assert out.counts == {}


def test_private_ip_loopback_and_commit_sha_are_kept() -> None:
    sha = "3031ee38" + "c0ffee12" + "34abcdef" + "5678dead" + "beef9012"
    digest = "9f86d081" * 8
    assert len(sha) == 40 and len(digest) == 64
    text = (
        "dev box 192.168.1.10, vpn 10.0.0.7, docker 172.20.1.1, loopback 127.0.0.1 "
        f"bound to 0.0.0.0; commit {sha} fixed it and the blob is {digest}."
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


def test_high_entropy_token_is_masked() -> None:
    token = "Xq7Lm2Pz9Rk4Tv8Wn3Bh6Jd1Fy5Gc0Ns"
    assert len(set(token)) == 32 and shannon_entropy(token) == 5.0
    out = redact_text(f"the blob {token} came back")
    assert out.text == "the blob [REDACTED:high-entropy] came back"
    assert out.counts == {"high-entropy": 1}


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
        "Priya paid with 4111 1111 1111 1111 from GB82WEST12345698765432 at 203.0.113.9; "
        "the blob Xq7Lm2Pz9Rk4Tv8Wn3Bh6Jd1Fy5Gc0Ns, call +44 20 7946 0958."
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
        def sub(self, *args: object, **kwargs: object) -> str:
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
    assert text('API_TOKEN="FakeValue00"') == 'API_TOKEN="[REDACTED:assigned-secret]"'
    assert text("digest: 0123456789abcdef0123456789abcdef") == "digest: [REDACTED:assigned-hex]"


def test_helpers() -> None:
    assert mask("email") == "[REDACTED:email]"
    assert luhn_ok("4111111111111111") and luhn_ok("5555555555554444")
    assert not luhn_ok("4111111111111112") and not luhn_ok("") and not luhn_ok("4111 1111")
    assert iban_ok("GB82WEST12345698765432") and iban_ok("GB82 WEST 1234 5698 7654 32")
    assert not iban_ok("GB83WEST12345698765432") and not iban_ok("GB82WEST!")
    assert shannon_entropy("") == 0.0 and shannon_entropy("aaaa") == 0.0
    assert shannon_entropy("ab") == 1.0


def test_rules_are_ordered_and_labelled() -> None:
    labels = [rule.label for rule in RULES]
    assert labels[:3] == ["tavily-key", "context7-key", "anthropic-key"]
    assert labels[-1] == "high-entropy" and len(labels) == len(set(labels)) == 29
    prefixed = {rule.label for rule in RULES if rule.keep_prefix}
    assert prefixed == {"auth-header", "url-credentials", "assigned-secret", "assigned-hex"}
