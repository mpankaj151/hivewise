"""Deterministic redaction: the first privacy step, run before any model sees the text.

Every chunk of every harvested document passes `redact_text`. It is a fixed, ordered list
of labelled regular expressions plus a few validators, so the same text always gives the
same output and no model is involved. A match is replaced by `[REDACTED:<label>]`. Rules
with `keep_prefix` keep group 1 (the name and separator, as in `API_KEY=` or
`Authorization: Bearer `) and mask only group 2, so a reader can still see which
credential was present.

Rules run in order, each on the output of the one before. The vendor rules come first so
a token is masked under its own label even when it appears bare; the generic
`assigned-secret` and `high-entropy` rules near the end catch what they miss.

Two properties the pipeline relies on:

* Idempotent. A match lying inside an existing mask is left alone, and an assigned value
  that is already a mask is not re-masked, so redacting redacted text changes nothing.
* Fail closed. Any internal error becomes `RedactionError`, whose message names only the
  exception type. The caller drops the chunk; it never reaches a model.

The secret-shape rules and their ordering are adapted from session-browser's `redact.py`
(MIT, see NOTICE). The personal-detail rules after `assigned-hex` are Hivewise's own.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import NamedTuple

from pydantic import BaseModel, ConfigDict

from hivewise_core.errors import RedactionError


class Redaction(BaseModel):
    """Redacted text and how many replacements each label made (labels with none are absent)."""

    model_config = ConfigDict(frozen=True)

    text: str
    counts: dict[str, int]


class Rule(NamedTuple):
    label: str
    pattern: re.Pattern[str]
    keep_prefix: bool  # True: keep group 1, mask group 2; False: mask the whole match


def mask(label: str) -> str:
    return f"[REDACTED:{label}]"


_MASK = re.compile(r"\[REDACTED:[a-z0-9-]+\]")
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_TOKEN = r"A-Za-z0-9+/=_\-"

RULES: tuple[Rule, ...] = (
    Rule("tavily-key", re.compile(r"tvly-[A-Za-z0-9_\-]{10,}"), False),
    Rule("context7-key", re.compile(r"ctx7sk-[A-Za-z0-9_\-]{10,}"), False),
    # "sk-ant-..." also fits the OpenAI rule below; listing Anthropic first gives it its label.
    Rule("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), False),
    Rule("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), False),
    Rule("github-fine-pat", re.compile(r"github_pat_[A-Za-z0-9_]{22,}"), False),
    # The letter after "gh" is the token kind: personal, OAuth, user, server, refresh.
    Rule("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), False),
    Rule("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}"), False),
    Rule("slack-token", re.compile(r"xox[a-z]-[A-Za-z0-9-]{10,}"), False),
    Rule("google-key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}"), False),
    Rule("aws-key", re.compile(r"AKIA[0-9A-Z]{16}"), False),
    Rule("stripe-key", re.compile(r"\b[rps]k_(?:live|test)_[A-Za-z0-9]{10,}"), False),
    Rule("stripe-webhook-secret", re.compile(r"\bwhsec_[A-Za-z0-9]{10,}"), False),
    # The webhook URL is itself the credential: anyone holding it can post.
    Rule("slack-webhook", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/_\-]{20,}"), False),
    Rule("huggingface-token", re.compile(r"\bhf_[A-Za-z0-9]{30,}"), False),
    Rule("gitlab-pat", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), False),
    Rule("pypi-token", re.compile(r"\bpypi-[A-Za-z0-9_\-]{32,}"), False),
    # Any scheme or none: "Authorization: Bearer x", '"authorization": "x"', "Authorization: x".
    Rule(
        "auth-header",
        re.compile(
            r"(?i)(\bauthorization\b['\"]?\s*[:=]\s*['\"]?(?:(?:basic|bearer|token)\s+)?)"
            r"([A-Za-z0-9._~+/=\-]{8,})"
        ),
        True,
    ),
    Rule("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{20,}"), False),
    # scheme://user:password@host keeps "://user:" and the host; the lookahead needs the "@".
    Rule("url-credentials", re.compile(r"(://[^/\s:@'\"]{1,64}:)([^/\s:@'\"]{3,256})(?=@)"), True),
    # Three base64url parts; the header starts "eyJ", which is base64 for '{"'.
    Rule(
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
        False,
    ),
    # Header line through footer line; non-greedy, so two keys give two masks.
    Rule(
        "private-key-block",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?"
            r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----",
            re.S,
        ),
        False,
    ),
    # A secret-ish name, or any name in a shell export, then a value of 6+ characters that
    # is not already a mask. "[_-]key" rather than bare "key" spares dict-literal "key=".
    Rule(
        "assigned-secret",
        re.compile(
            r"(?i)((?:['\"]?\b[A-Z0-9_]*(?:secret|api[_-]?key|token|password|passwd"
            r"|access[_-]?key|[_-]key|credentials?)[A-Z0-9_]*\b['\"]?\s*[:=]"
            r"|\bexport\s+[A-Z_][A-Z0-9_]*\s*=)\s*['\"]?)"
            r"((?!\[REDACTED:)[^\s'\"]{6,})"
        ),
        True,
    ),
    # Hex of 32+ only in a value position: a bare commit SHA in prose stays searchable.
    Rule("assigned-hex", re.compile(r"([=:]\s*['\"]?|['\"])([0-9a-fA-F]{32,})\b"), True),
    Rule("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), False),
    # Masked only with 10 to 15 digits. A word character or hyphen on either side, a dot
    # before, or ".<digit>" after means an id or a dotted number, not a phone (UUID tails,
    # build-1234567890); a sentence's closing full stop is fine.
    Rule(
        "phone",
        re.compile(
            r"(?<![\w.-])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})(?:[\s.-]?\d{2,4}){2,3}"
            r"(?![\w-]|\.\d)"
        ),
        False,
    ),
    # Public addresses only; private ranges, loopback and 0.0.0.0 are kept.
    Rule("ipv4", re.compile(rf"(?<![\w.]){_OCTET}(?:\.{_OCTET}){{3}}(?!\w|\.[0-9])"), False),
    Rule("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"), False),
    Rule("card", re.compile(r"(?<![0-9])[0-9](?:[ -]?[0-9]){12,18}(?![0-9])"), False),
    Rule("high-entropy", re.compile(rf"(?<![{_TOKEN}])[{_TOKEN}]{{20,}}"), False),
)

# Identifiers that look random but are not secrets: ULID, UUID, commit SHA, sha256 digest.
_NOT_SECRET = re.compile(
    r"[0-9A-HJKMNP-TV-Z]{26}"
    r"|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}"
)
_DOTTED_QUAD = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}")
_MIN_ENTROPY = 4.5


def shannon_entropy(text: str) -> float:
    """Bits per character of `text`'s character distribution; 0.0 for empty text."""
    n = len(text)
    return sum(c / n * math.log2(n / c) for c in Counter(text).values()) if n else 0.0


def luhn_ok(digits: str) -> bool:
    """True when `digits` is all ASCII digits and passes the Luhn check."""
    if not (digits.isascii() and digits.isdigit()):
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def iban_ok(candidate: str) -> bool:
    """True when `candidate` (spaces allowed) has the IBAN shape and its mod 97 is 1."""
    compact = candidate.replace(" ", "")
    if not _IBAN.fullmatch(compact):
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(ch, 36)) for ch in rearranged)) % 97 == 1


def _phone_ok(candidate: str) -> bool:
    if _DOTTED_QUAD.fullmatch(candidate):
        return False  # an address, left to the ipv4 rule
    return 10 <= sum(ch.isdigit() for ch in candidate) <= 15


def _public_ipv4(candidate: str) -> bool:
    first, second = (int(part) for part in candidate.split(".")[:2])
    private = (
        first in (10, 127)
        or (first == 192 and second == 168)
        or (first == 172 and 16 <= second <= 31)
        or candidate == "0.0.0.0"
    )
    return not private


def _card_ok(candidate: str) -> bool:
    return luhn_ok(candidate.replace(" ", "").replace("-", ""))


def _high_entropy(token: str) -> bool:
    if _NOT_SECRET.fullmatch(token):
        return False
    if not (any(ch.isdigit() for ch in token) and any(ch.isalpha() for ch in token)):
        return False
    return shannon_entropy(token) >= _MIN_ENTROPY


# Rules whose candidate is masked only when its validator agrees.
_ACCEPT: dict[str, Callable[[str], bool]] = {
    "phone": _phone_ok,
    "ipv4": _public_ipv4,
    "iban": iban_ok,
    "card": _card_ok,
    "high-entropy": _high_entropy,
}


def _blocklist_rule(entries: Sequence[str]) -> Rule | None:
    words = sorted(
        {entry.strip() for entry in entries if entry.strip()}, key=lambda w: (-len(w), w)
    )
    if not words:
        return None
    alternation = "|".join(re.escape(word) for word in words)
    return Rule("blocklist", re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.I), False)


def _apply(rule: Rule, text: str, counts: dict[str, int]) -> str:
    masks = [m.span() for m in _MASK.finditer(text)]
    accept = _ACCEPT.get(rule.label)
    group = 2 if rule.keep_prefix else 0
    hits = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal hits
        start, end = match.span(group)
        if any(s <= start and end <= e for s, e in masks):
            return match.group(0)  # inside a mask an earlier rule wrote
        if accept is not None and not accept(match.group(group)):
            return match.group(0)
        hits += 1
        return (match.group(1) if rule.keep_prefix else "") + mask(rule.label)

    out = rule.pattern.sub(replace, text)
    if hits:
        counts[rule.label] = counts.get(rule.label, 0) + hits
    return out


def redact_text(text: str, *, blocklist: Sequence[str] = ()) -> Redaction:
    """Apply every rule in order, then the blocklist (whole word, case-insensitive).

    Raises `RedactionError` on any internal failure. Its message names only the exception
    type, never the text, and it carries no cause or context that could quote the text.
    """
    failure = ""
    try:
        counts: dict[str, int] = {}
        out = text
        block = _blocklist_rule(blocklist)
        for rule in RULES if block is None else (*RULES, block):
            out = _apply(rule, out, counts)
        return Redaction(text=out, counts=counts)
    except Exception as exc:
        failure = type(exc).__name__
    # Raised outside the handler so the original exception is not attached as context.
    raise RedactionError(f"redaction failed: {failure}")
