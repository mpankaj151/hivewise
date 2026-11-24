"""Deterministic redaction: the first privacy step, run before any model sees the text.

Every chunk of every harvested document passes `redact_text`. It is a fixed, ordered list
of labelled regular expressions plus a few checks, so the same text always gives the same
output and no model is involved. A match is replaced by `[REDACTED:<label>]`. Rules with
`keep_prefix` keep group 1 (the name and separator, as in `API_KEY=` or
`Authorization: Bearer `) and mask only group 2, so a reader can still see which
credential was present.

Rules run in order, each on the output of the one before. The vendor rules come first so
a token is masked under its own label even when it appears bare; the generic
`assigned-secret` and `high-entropy` rules near the end catch what they miss. A few rules
match a loose candidate and then decide what inside it to mask: a card number followed by
an expiry date or a CVV is still found, a phone number followed by an extension keeps the
extension, and `phone`, which runs first, leaves alone the digits a valid IBAN or card will
claim.

Two properties the pipeline relies on:

* Idempotent. A match lying inside an existing mask is left alone, and an assigned value
  that is already a mask is not re-masked, so redacting redacted text changes nothing.
* Fail closed. Any internal error becomes `RedactionError`, whose message names only the
  exception type. The caller drops the chunk; it never reaches a model.

The secret-shape rules and their ordering are adapted from session-browser's `redact.py`
(MIT, see NOTICE). The personal-detail rules after `assigned-hex` are Hivewise's own.
"""

from __future__ import annotations

import functools
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from typing import NamedTuple

from pydantic import BaseModel, ConfigDict

from hivewise_core.errors import RedactionError
from hivewise_core.sanitize import one_line_safe

Span = tuple[int, int]
Finder = Callable[[re.Match[str]], list[Span]]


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


# What `mask` writes, for any label.
MASK_PATTERN = re.compile(r"\[REDACTED:[a-z0-9-]+\]")
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_TOKEN = r"A-Za-z0-9+/=_\-"
# `pass` and `pwd` name a secret only as a later part of a name (DB_PASS, REDIS_PASS,
# PGPASS, SSHPASS, MYSQL_PWD), never inside a longer word or as a bare word, so PASSED,
# BYPASS, COMPASS, passport, the shell's own PWD and "pass:" in prose stay readable.
_PASS_PART = (
    r"(?<=[a-z0-9_])(?<!by)(?<!com)(?<!sur)(?<!tres)(?<!over)(?<!under)"
    r"pass(?:wd|word)?(?![a-z])"
)
_PWD_PART = r"(?<=[a-z0-9_])pwd(?![a-z])"
_SECRET_WORDS = (
    r"secret|api[_-]?key|token|password|passwd|access[_-]?key|[_-]key|credentials?"
    rf"|{_PASS_PART}|{_PWD_PART}"
)

# A word character, hyphen or dot before, or a word character, hyphen or ".<digit>" after,
# means an id or a dotted number (UUID tails, build-1234567890, 1.2.3.4); a sentence's
# closing full stop is fine. A candidate never starts at an ISO date or a dotted quad.
_PHONE_CANDIDATE = re.compile(
    r"(?<![\w.-])(?!(?:19|20)\d\d[-./]\d\d[-./]\d\d|\d{1,3}(?:\.\d{1,3}){3}(?!\d))"
    r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})(?:[\s.-]?\d{2,4}){2,3}(?![\w-]|\.\d)"
)
# Compact, or in groups of four with single spaces (GB82 WEST 1234 5698 7654 32).
_IBAN_CANDIDATE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
# A run of 13+ digits with single spaces or dashes; `_card_spans` finds the card inside.
_CARD_CANDIDATE = re.compile(r"(?<![0-9])[0-9](?:[ -]?[0-9]){12,}(?![0-9])")
# The loose shapes of the numbers redaction recognises only whole: a cut at whitespace
# inside a match would leave groups that neither side's redaction masks (ruling R21).
NUMBER_CANDIDATES: tuple[re.Pattern[str], ...] = (
    _PHONE_CANDIDATE,
    _IBAN_CANDIDATE,
    _CARD_CANDIDATE,
)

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
    # curl -u / --user name:password keeps "-u name:"; the name may be an email address
    # (the Jira and Zendesk API shape). A numeric uid:gid, as in `docker run -u 1000:1000`,
    # is not a password, and a name that is already a mask is not matched again.
    Rule(
        "basic-auth",
        re.compile(
            r"(?<![\w-])((?:-u\s*|--user(?:\s+|=))['\"]?(?![0-9]+:[0-9]+(?![^\s'\"]))"
            r"[^\s:'\"\[\]]{1,64}:)((?!\[REDACTED:)[^\s'\"]+)"
        ),
        True,
    ),
    # Three base64url parts; the header starts "eyJ", which is base64 for '{"'.
    Rule(
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
        False,
    ),
    # The MAC half of a sealed value (`session.seal`: base64url, a ".", 64 lowercase hex),
    # which `_NOT_SECRET` would spare as a digest: a link, enrol or CLI code, a session
    # cookie, an on-behalf-of grant. Hex after the 64th digit is left. No look-around.
    Rule("sealed-mac", re.compile(r"\.[0-9a-f]{64}"), False),
    # Header line through footer line, or through the end of the text when the footer is
    # missing (a truncated log); non-greedy, so two keys give two masks.
    Rule(
        "private-key-block",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [^-]+-----|\Z)", re.S
        ),
        False,
    ),
    # A secret-ish name with any value of 6+ characters, or a shell export of any other name
    # whose value looks like a credential: 16+ characters with a letter and a digit and no
    # "/", "$" or "~" (so PATH, NODE_ENV and AWS_REGION stay readable). A value that is
    # already a mask is left alone. "[_-]key" rather than bare "key" spares dict-literal "key=".
    Rule(
        "assigned-secret",
        re.compile(
            rf"(?i)((?:['\"]?\b[A-Z0-9_]*(?:{_SECRET_WORDS})[A-Z0-9_]*\b['\"]?\s*[:=]\s*['\"]?"
            r"|\bexport\s+[A-Z_][A-Z0-9_]*=['\"]?"
            r"(?=[^\s'\"/$~]{16,}(?![^\s'\"]))(?=[^\s'\"]*?[0-9])(?=[^\s'\"]*?[A-Z])))"
            r"((?!\[REDACTED:)[^\s'\"]{6,})"
        ),
        True,
    ),
    # Hex of 32+ only in a value position: a bare commit SHA in prose stays searchable, and
    # so does a 40- or 64-character value named like a hash (commit: <sha>, @sha256:<digest>).
    Rule("assigned-hex", re.compile(r"([=:]\s*['\"]?|['\"])([0-9a-fA-F]{32,})\b"), True),
    Rule("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), False),
    # 10 to 15 digits; an unbroken run only with a leading + or 0 (see `_phone_spans`).
    Rule("phone", _PHONE_CANDIDATE, False),
    # Public addresses only; private ranges, loopback and 0.0.0.0 are kept.
    Rule("ipv4", re.compile(rf"(?<![\w.]){_OCTET}(?:\.{_OCTET}){{3}}(?!\w|\.[0-9])"), False),
    Rule("iban", _IBAN_CANDIDATE, False),
    Rule("card", _CARD_CANDIDATE, False),
    Rule("high-entropy", re.compile(rf"(?<![{_TOKEN}])[{_TOKEN}]{{20,}}"), False),
)
_EMAIL = next(rule for rule in RULES if rule.label == "email")

# Identifiers that look random but are not secrets: ULID, UUID, commit SHA, sha256 digest.
_NOT_SECRET = re.compile(
    r"[0-9A-HJKMNP-TV-Z]{26}"
    r"|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}"
)
_HEX = re.compile(r"[0-9a-fA-F]+")
_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}")
_DIGIT_RUN = re.compile(r"\d+")
_CARD_SHAPED = re.compile(r"\d{4}(?:[\s.-]\d{4}){3,}")
_NAME_BEFORE = re.compile(r"([A-Za-z0-9_.\-]+)['\"]?\s*$")
# Exact names only (compared lower-cased): a name merely ending in one, such as
# WEBHOOK_HASH or HMAC_SHA256, may hold a secret.
_HASH_NAMES = frozenset(
    {"sha", "sha1", "sha256", "commit", "digest", "rev", "ref", "hash", "image"}
    | {"git_commit", "github_sha", "ci_commit_sha", "commit_sha", "head_sha", "base_sha"}
)
_PART_SEP = re.compile(r"[-_=]")
_PLAIN = re.compile(r"[a-z]+|[A-Z]+|[0-9]+|v[0-9]+")
_LOWER_WORD = re.compile(r"[a-z]{4,}")
_LOWER_ALNUM = re.compile(r"[a-z0-9]{1,8}")
# Possessive pieces, so a near miss fails in linear time instead of backtracking.
_CAMEL = re.compile(r"(?:[A-Z][a-z]{2,}+|[a-z]{3,}+|[0-9]{1,4}+)++")
_ENTROPY_FACTOR = 0.85
# Card layouts as digit-group sizes; 0 stands for a last group of 1 to 7 digits.
_CARD_LAYOUTS = ((4, 4, 4, 4, 3), (4, 4, 4, 0), (4, 6, 5), (4, 6, 4))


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


def _letter_and_digit(text: str) -> bool:
    return any(ch.isdigit() for ch in text) and any(ch.isalpha() for ch in text)


def _overlaps(span: Span, spans: Sequence[Span]) -> bool:
    return any(start < span[1] and span[0] < end for start, end in spans)


def _when(ok: Callable[[str], bool]) -> Finder:
    def find(match: re.Match[str]) -> list[Span]:
        return [match.span()] if ok(match.group()) else []

    return find


def _public_ipv4(candidate: str) -> bool:
    first, second = (int(part) for part in candidate.split(".")[:2])
    private = (
        first in (10, 127)
        or (first == 192 and second == 168)
        or (first == 172 and 16 <= second <= 31)
        or candidate == "0.0.0.0"
    )
    return not private


def _word(part: str) -> bool:
    return bool(_PLAIN.fullmatch(part) or _CAMEL.fullmatch(part))


def _natural_segment(segment: str) -> bool:
    parts = [part for part in _PART_SEP.split(segment) if part]
    # Every part a camelCase word, or short and plain: lower, upper, digits or v<digits>.
    if all((len(p) <= 4 and _PLAIN.fullmatch(p)) or _CAMEL.fullmatch(p) for p in parts):
        return True
    # A slug of words with at most one short lowercase-and-digits part (m2a, 2xkqz).
    odd = [part for part in parts if not _word(part)]
    return (
        len(parts) >= 3
        and all(len(part) <= 12 for part in parts)
        and any(_LOWER_WORD.fullmatch(part) for part in parts)
        and len(odd) <= 1
        and all(_LOWER_ALNUM.fullmatch(part) for part in odd)
    )


def _identifier_like(token: str) -> bool:
    """Slugs (ENG-4821-followup-v2), camelCase names (UserProfile2024Component),
    assignments of them (AWS_REGION=eu-west-1) and paths made of them
    (src/v2/UserProfile2024/index), checked one `/` segment at a time.

    Segmented secrets do not pass. On 20,000 random tokens per shape, it exempted at most
    0.2% of word-word-<12 base62>, word_word_<8>_<8> and five dash-joined groups of four,
    and at most 0.1% of plain base62, base64, base64url and hex tokens of 20 to 40 characters.
    """
    return all(_natural_segment(segment) for segment in token.split("/") if segment)


def _high_entropy(token: str) -> bool:
    """Entropy near the most a token of this length and alphabet can carry."""
    if _NOT_SECRET.fullmatch(token) or not _letter_and_digit(token) or _identifier_like(token):
        return False
    alphabet = 16 if _HEX.fullmatch(token) else 62
    return shannon_entropy(token) >= _ENTROPY_FACTOR * math.log2(min(len(token), alphabet))


def _assigned_hex_spans(match: re.Match[str]) -> list[Span]:
    """Mask the value unless it is 40 or 64 hex and the name before it is exactly a hash
    name (`commit:`, `"sha":`, `@sha256:`) or a CI commit variable (`GITHUB_SHA=`)."""
    if len(match.group(2)) in (40, 64):
        name = _NAME_BEFORE.search(match.string, max(0, match.start() - 64), match.start())
        if name and name.group(1).lower() in _HASH_NAMES:
            return []
    return [match.span(2)]


def _iban_spans(match: re.Match[str]) -> list[Span]:
    """The candidate, or its longest prefix ending at a space, that passes mod 97."""
    candidate, start = match.group(), match.start()
    end = len(candidate)
    while end > 0:
        if iban_ok(candidate[:end]):
            return [(start, start + end)]
        end = candidate.rfind(" ", 0, end)
    return []


def _card_end(candidate: str, runs: Sequence[Span], i: int) -> int | None:
    """Index of the last digit group of a Luhn-valid card starting at group `i`, if any."""
    sizes = [end - begin for begin, end in runs[i : i + 5]]
    ends = [
        i + len(layout) - 1
        for layout in _CARD_LAYOUTS
        if len(sizes) >= len(layout)
        and all(
            want == got or (want == 0 and 1 <= got <= 7)
            for want, got in zip(layout, sizes, strict=False)
        )
    ]
    if 13 <= sizes[0] <= 19:
        ends.append(i)
    for j in ends:
        if luhn_ok(re.sub(r"[ -]", "", candidate[runs[i][0] : runs[j][1]])):
            return j
    return None


def _card_spans(match: re.Match[str]) -> list[Span]:
    """Every card in the run, so a leading step number or a trailing expiry or CVV is kept."""
    candidate, offset = match.group(), match.start()
    runs = [run.span() for run in _DIGIT_RUN.finditer(candidate)]
    spans: list[Span] = []
    i = 0
    while i < len(runs):
        j = _card_end(candidate, runs, i)
        if j is None:
            i += 1
            continue
        spans.append((offset + runs[i][0], offset + runs[j][1]))
        i = j + 1
    return spans


def _claimed_by_iban_or_card(text: str) -> list[Span]:
    spans = [span for m in _IBAN_CANDIDATE.finditer(text) for span in _iban_spans(m)]
    return spans + [span for m in _CARD_CANDIDATE.finditer(text) for span in _card_spans(m)]


def _phone_spans(match: re.Match[str], claimed: Sequence[Span]) -> list[Span]:
    """10 to 15 digits. An unbroken run counts only with a leading + or 0, so counters,
    timestamps and account ids stay readable. A separated candidate that is too long keeps
    its longest leading part that fits, so an extension after the number survives."""
    candidate, start = match.group(), match.start()
    if _CARD_SHAPED.fullmatch(candidate):
        return []  # four groups of four digits are the card rule's business
    bare = candidate.lstrip("+")
    if bare.isdigit():
        fits = candidate[0] in "+0" and 10 <= len(bare) <= 15
        windows = [match.span()] if fits else []
    else:
        windows, seen = [], 0
        for run in _DIGIT_RUN.finditer(candidate):
            seen += len(run.group())
            if 10 <= seen <= 15:
                windows.insert(0, (start, start + run.end()))
    return next(([w] for w in windows if not _overlaps(w, claimed)), [])


_FIND: dict[str, Finder] = {
    "assigned-hex": _assigned_hex_spans,
    "ipv4": _when(_public_ipv4),
    "iban": _iban_spans,
    "card": _card_spans,
    "high-entropy": _when(_high_entropy),
}


def _blocklist_rule(entries: Sequence[str]) -> Rule | None:
    words = sorted(
        {entry.strip() for entry in entries if entry.strip()}, key=lambda w: (-len(w), w)
    )
    if not words:
        return None
    alternation = "|".join(re.escape(word) for word in words)
    return Rule("blocklist", re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.I), False)


# A name typed with any of these apostrophes matches the others: O'Brien, O’Brien, OʼBrien.
_APOSTROPHES = {ord(ch): "['’ʼ]" for ch in "'’ʼ"}


@functools.lru_cache(maxsize=64)
def _name_rule(names: tuple[str, ...]) -> Rule | None:
    """Speaker names, whole word and case-insensitive, built as the blocklist rule is.

    Cached on the tuple of names (ruling RF3-3), so a team document's segments and labels,
    which all pass the one list of terms, share one compiled rule."""
    words = sorted(
        {unicodedata.normalize("NFC", name.strip()) for name in names if name.strip()},
        key=lambda w: (-len(w), w),
    )
    if not words:
        return None
    alternation = "|".join(re.escape(word).translate(_APOSTROPHES) for word in words)
    return Rule("name", re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE), False)


_EMAIL_LOCAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")


def _email_matches(text: str) -> Iterator[re.Match[str]]:
    """The matches `_EMAIL.pattern.finditer(text)` gives, in linear time.

    The pattern alone restarts at every character of a run with no `@`, which is quadratic.
    Every address holds exactly one `@`, so walk the `@`s instead: each can end one local
    part, which starts at the run of local-part characters before it and never before the
    end of the last match. A match starting later in that run would have the same tail, so
    anchoring at the run's start gives the leftmost match, as `finditer` does."""
    pattern = _EMAIL.pattern
    floor = 0
    at = text.find("@")
    while at != -1:
        start = at
        while start > floor and text[start - 1] in _EMAIL_LOCAL:
            start -= 1
        if start < at:
            match = pattern.match(text, start)
            if match is not None:
                yield match
                floor = match.end()
        at = text.find("@", max(at + 1, floor))


def _apply(rule: Rule, text: str, counts: dict[str, int]) -> str:
    masks = [m.span() for m in MASK_PATTERN.finditer(text)]
    group = 2 if rule.keep_prefix else 0
    find = _FIND.get(rule.label)
    if rule.label == "phone":
        # phone runs before iban and card but must not take their digits.
        claimed = _claimed_by_iban_or_card(text)

        def find_phone(match: re.Match[str]) -> list[Span]:
            return _phone_spans(match, claimed)

        find = find_phone
    hits = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal hits
        start, end = match.span(group)
        if any(s <= start and end <= e for s, e in masks):
            return match.group(0)  # inside a mask an earlier rule wrote
        spans = [(start, end)] if find is None else find(match)
        pieces, cursor = [], match.start()
        for span_start, span_end in spans:
            pieces += [match.string[cursor:span_start], mask(rule.label)]
            cursor = span_end
        pieces.append(match.string[cursor : match.end()])
        hits += len(spans)
        return "".join(pieces)

    matches = _email_matches(text) if rule is _EMAIL else rule.pattern.finditer(text)
    pieces, cursor = [], 0
    for match in matches:
        pieces += [text[cursor : match.start()], replace(match)]
        cursor = match.end()
    pieces.append(text[cursor:])
    out = "".join(pieces)
    if hits:
        counts[rule.label] = counts.get(rule.label, 0) + hits
    return out


def redact_text(
    text: str, *, blocklist: Sequence[str] = (), names: Sequence[str] = ()
) -> Redaction:
    """Apply every rule in order, then `names`, then the blocklist (both whole word,
    case-insensitive).

    `names` are the speaker names a team document's text may hold (`speakers.name_terms`),
    masked as `[REDACTED:name]`. When one is not blank, the text is put in NFC first (never
    NFKC) and every rule runs over the NFC text, so a name typed with a combining accent is
    masked as surely as a composed one. With no names the text keeps its normal form.

    Raises `RedactionError` on any internal failure. Its message names only the exception
    type, never the text, and it carries no cause or context that could quote the text.
    """
    failure = ""
    try:
        counts: dict[str, int] = {}
        named = _name_rule(tuple(names))
        out = text if named is None else unicodedata.normalize("NFC", text)
        block = _blocklist_rule(blocklist)
        for rule in (*RULES, *(extra for extra in (named, block) if extra is not None)):
            out = _apply(rule, out, counts)
        return Redaction(text=out, counts=counts)
    except Exception as exc:
        failure = type(exc).__name__
    # Raised outside the handler so the original exception is not attached as context.
    raise RedactionError(f"redaction failed: {failure}")


def only_masks(text: str) -> bool:
    """Whether nothing but whitespace is left once every `[REDACTED:<label>]` is removed."""
    return not MASK_PATTERN.sub("", text).strip()


def redact_line(text: str | None, *, blocklist: Sequence[str]) -> str | None:
    """`text` as the deterministic rules and `blocklist` leave it (`redact_text`), as one
    safe line; None for None and for text that leaves nothing. The one rule a key
    revocation's reason is stored by, by `kb key revoke` and the server alike."""
    if text is None:
        return None
    return one_line_safe(redact_text(text, blocklist=blocklist).text) or None
