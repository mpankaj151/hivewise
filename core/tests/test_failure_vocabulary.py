"""Final review I-2: a connector's and a transport's failure message is a fixed vocabulary, so
`harvest_source`, the outbox and `kb status` may keep it. Every raise site is pinned here: a
constant message must match its pattern, and any other is one of the reviewed expressions
below, each built from a fixed prefix and a word that is never a path, a name or server text.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

from hivewise_core.errors import (
    CONNECTOR_FAILURE,
    TRANSPORT_FAILURE,
    ConnectorError,
    RecipientUnreachable,
    TransportError,
    failure_reason,
    failure_type,
    fixed_message,
)

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = [
    ROOT / "core" / "hivewise_core",
    ROOT / "connectors" / "hivewise_connectors",
    ROOT / "server" / "hivewise_server",
    ROOT / "harvester" / "hivewise_harvester",
]
_PATTERNS = {
    "ConnectorError": CONNECTOR_FAILURE,
    "TransportError": TRANSPORT_FAILURE,
    "RecipientUnreachable": TRANSPORT_FAILURE,
}

# Each message that is no constant, by module and call. `error` in the Slack connector is
# `f"slack:{exc.method}:{exc.error}"` of a SlackError: a method of `SLACK_METHOD` and a word of
# `SLACK_ERROR_WORD`, `http_<status>`, a fixed word or an exception's type name. In the
# transports, `error` is that same SlackError word, and `failed` an exception's type name.
REVIEWED = Counter(
    {
        ("connectors/hivewise_connectors/slack_channel.py", "ConnectorError(error)"): 2,
        ("server/hivewise_server/transports/slack.py", "RecipientUnreachable(f'slack:{error}')"): 1,
        ("server/hivewise_server/transports/slack.py", "TransportError(f'slack:{error}')"): 2,
        ("server/hivewise_server/transports/slack.py", "TransportError(f'slack:{failed}')"): 2,
        ("server/hivewise_server/transports/email.py", "TransportError(f'smtp:{failed}')"): 2,
        ("server/hivewise_server/transports/email.py", "RecipientUnreachable(f'smtp:{failed}')"): 1,
        ("server/hivewise_server/transports/email.py", "TransportError(f'email:{failed}')"): 1,
    }
)


def _raise_sites() -> tuple[list[tuple[str, str, str]], Counter[tuple[str, str]]]:
    """(module, error type, constant message) of each call with a constant message, and the
    count of every other call by module and source."""
    constants: list[tuple[str, str, str]] = []
    others: Counter[tuple[str, str]] = Counter()
    for package in PACKAGES:
        for path in sorted(package.rglob("*.py")):
            module = path.relative_to(ROOT).as_posix()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name not in _PATTERNS:
                    continue
                [arg] = node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    constants.append((module, name, arg.value))
                else:
                    others[(module, ast.unparse(node))] += 1
    return constants, others


def test_every_raise_site_names_a_fixed_word() -> None:
    constants, others = _raise_sites()
    assert len(constants) >= 20  # the scan found the raise sites
    unfixed = [site for site in constants if _PATTERNS[site[1]].fullmatch(site[2]) is None]
    assert unfixed == []
    assert others == REVIEWED


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (
            ConnectorError("slack:conversations.history:not_in_channel"),
            "ConnectorError:slack:conversations.history:not_in_channel",
        ),
        (ConnectorError("meetings:folder"), "ConnectorError:meetings:folder"),
        (ConnectorError("503"), "ConnectorError"),
        (ConnectorError("meetings: /srv/Priya Shah.md"), "ConnectorError"),
        (ConnectorError("slack:" + "a" * 65), "ConnectorError"),
        (TransportError("slack:missing_scope"), "TransportError:slack:missing_scope"),
        (TransportError("chain:unknown_transport"), "TransportError:chain:unknown_transport"),
        (RecipientUnreachable("email:no_address"), "RecipientUnreachable:email:no_address"),
        (TransportError("smtp:conversations.open:x"), "TransportError"),
        (TransportError("slack:invalid auth for xoxb-1"), "TransportError"),
        (RecipientUnreachable("gone"), "RecipientUnreachable"),
        (ValueError("slack:missing_scope"), "ValueError"),
    ],
)
def test_a_failure_keeps_its_word_only_from_the_vocabulary(exc: Exception, reason: str) -> None:
    assert failure_reason(exc) == reason
    assert failure_type(reason) == type(exc).__name__
    assert fixed_message(exc) == (reason.partition(":")[2] or None)


def test_the_failure_patterns_are_pinned_and_linear() -> None:  # ruling R7-1
    assert CONNECTOR_FAILURE.pattern == (
        r"(?:slack|meetings):(?:[a-z]+(?:\.[a-zA-Z]+)+:)?[A-Za-z0-9_]{1,64}"
    )
    assert TRANSPORT_FAILURE.pattern == r"(?:slack|email|smtp|chain):[A-Za-z0-9_]{1,64}"
    hostile = "slack:" + "a." * 50_000 + "!"
    assert CONNECTOR_FAILURE.fullmatch(hostile) is None
    assert TRANSPORT_FAILURE.fullmatch("slack:" + "a" * 100_000) is None
    assert failure_type(None) is None
