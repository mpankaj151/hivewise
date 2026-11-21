"""The Slack transport: a notice as a direct message, a dispute thread as a group direct
message, each only to people whose Slack id is linked (spec Architecture > Notifier).

`deliver_due` has already decided who may receive what and rendered it through the
recipient's reader. This transport reaches exactly those people, at `slack_address`, with
text that is literal in Slack: escaped by `slack_escape`, sent with `mrkdwn=false` and
`parse=none`, and never unfurled, so no item text pings, mentions or links. A message with
buttons carries that text as a `plain_text` section, which renders no markup either.

A send is one `conversations.open` and one `chat.postMessage`. `RecipientUnreachable` is
raised only when nothing was posted: before any call for a missing address, or when Slack
refused the conversation or the post with a word that says so. Every other failure, a
timeout or a rate limit among them, may follow a post that arrived, so it is a plain
`TransportError` the outbox retries. No call waits: the client's `waits_left` stays 0.
No other exception leaves `send` or `delete` (ruling T9-4): any other is a `TransportError`
naming its type alone, and each error is raised outside the handler that caught its cause,
so it carries no other exception.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from hivewise_core.errors import RecipientUnreachable, TransportError
from hivewise_core.identities import slack_address
from hivewise_core.notifier import Action, Delivery, Rendered
from hivewise_core.schema import ITEM_ID_PATTERN
from hivewise_core.slack import SlackClient, SlackError, slack_escape
from hivewise_core.store import Store

# Slack's limits: a section's text, a conversation's members, an actions block's elements.
TEXT_LIMIT = 3000
MAX_RECIPIENTS = 8
BUTTONS_PER_BLOCK = 24

# Slack's answers that say nothing was posted, by the call that gave them.
_UNREACHABLE_OPEN = frozenset(
    {
        "user_not_found",
        "user_disabled",
        "user_not_visible",
        "invalid_user_combination",
        "too_many_users",
        "not_enough_users",
    }
)
_UNREACHABLE_POST = frozenset({"channel_not_found", "is_archived", "not_in_channel"})

# chat.delete's answers: the message is gone, or it can never be deleted. A refusal that
# never passes is undeletable at once, for the erasure report, never retried. Checked
# 2026-11-21. The docs.slack.dev chat.delete reference lists `cant_delete_message`,
# `channel_not_found` and `invalid_channel_id`. Only Slack's OpenAPI spec
# (slackapi/slack-api-specs, web-api/slack_web_openapi_v2.json) lists
# `compliance_exports_prevent_deletion`, a workspace policy. Neither source lists
# `is_archived` for chat.delete; it is kept here so an archived conversation fails closed.
_GONE = frozenset({"message_not_found"})
_UNDELETABLE = frozenset(
    {
        "cant_delete_message",
        "channel_not_found",
        "invalid_channel_id",
        "compliance_exports_prevent_deletion",
        "is_archived",
    }
)

_LABELS: dict[str, str] = {"confirm_answer": "Confirm", "reject_answer": "Not an answer"}
_VALUE_KEYS = frozenset({"k", "q", "a"})


def action_value(action: Action) -> str:
    """A button's value: the action's kind and its two ids, as compact JSON."""
    return json.dumps(
        {"k": action.kind, "q": action.question_id, "a": action.answer_id},
        separators=(",", ":"),
    )


def read_action(value: str) -> Action | None:
    """The action a button's value names, labelled as `render` labels it; None for any
    value `action_value` does not make: not JSON, not an object of exactly the keys k, q
    and a each a string, a kind of neither action, or an id of another shape."""
    try:
        data: Any = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != _VALUE_KEYS:
        return None
    kind, question_id, answer_id = data["k"], data["q"], data["a"]
    if not all(isinstance(field, str) for field in (kind, question_id, answer_id)):
        return None
    label = _LABELS.get(kind)
    if label is None or not all(_is_item_id(i) for i in (question_id, answer_id)):
        return None
    return Action(kind=kind, question_id=question_id, answer_id=answer_id, label=label)


def _is_item_id(value: str) -> bool:
    # fullmatch: the pattern's `$` alone would let a trailing newline through.
    return re.fullmatch(ITEM_ID_PATTERN, value) is not None


def _button(index: int, action: Action) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "action_id": f"hw_{action.kind}_{index}",
        "text": {"type": "plain_text", "text": f"{action.label} ({action.answer_id[-6:]})"},
        "value": action_value(action),
    }
    if action.kind == "confirm_answer":
        button["style"] = "primary"
    return button


def text_section(block_id: str, text: str) -> dict[str, Any]:
    """A section block showing `text` literally: a `plain_text` object renders no markup
    (`*bold*`, `_italic_`, `~strike~`, code) and no emoji shortcode. `text` is already
    escaped by its caller (`slack_escape`)."""
    return {
        "type": "section",
        "block_id": block_id,
        "text": {"type": "plain_text", "text": text, "emoji": False},
    }


def slack_message(rendered: Rendered, *, key: str, buttons: bool) -> dict[str, str]:
    """The `chat.postMessage` arguments beside `channel`: the escaped text, sent literal and
    never unfurled; and, only when `buttons` and the message has actions, the blocks: the
    same text as one `text_section`, then the buttons, at most `BUTTONS_PER_BLOCK` to an
    actions block."""
    text = slack_escape("\n".join([rendered.title, *rendered.lines]), limit=TEXT_LIMIT)
    message = {
        "text": text,
        "mrkdwn": "false",
        "parse": "none",
        "unfurl_links": "false",
        "unfurl_media": "false",
    }
    if buttons and rendered.actions:
        elements = [_button(i, action) for i, action in enumerate(rendered.actions)]
        blocks: list[dict[str, Any]] = [text_section(f"hw:{key}:text", text)]
        for n, start in enumerate(range(0, len(elements), BUTTONS_PER_BLOCK)):
            blocks.append(
                {
                    "type": "actions",
                    "block_id": f"hw:{key}:a{n}",
                    "elements": elements[start : start + BUTTONS_PER_BLOCK],
                }
            )
        message["blocks"] = json.dumps(blocks)
    return message


def _failure(error: str, unreachable: frozenset[str]) -> TransportError:
    """`RecipientUnreachable` when Slack's word says nothing was posted, else a retry."""
    if error in unreachable:
        return RecipientUnreachable(f"slack:{error}")
    return TransportError(f"slack:{error}")


def _text(answer: dict[str, Any], *path: str) -> str | None:
    """The non-empty string at `path` in a Slack answer, else None."""
    value: Any = answer
    for name in path:
        value = value.get(name) if isinstance(value, dict) else None
    return value if isinstance(value, str) and value else None


class SlackTransport:
    """Sends through one bot token's `SlackClient` to the linked Slack ids of stored persons.

    `buttons` adds the confirm buttons to a message that has actions; `build_transport`
    turns it on exactly while `[slack] app` is, since only the app answers a press.
    """

    name = "slack"

    def __init__(self, client: SlackClient, store: Store, *, buttons: bool = False) -> None:
        self.client = client
        self.store = store
        self.buttons = buttons

    def _addresses(self, recipients: Sequence[str]) -> list[str]:
        """Each recipient's linked Slack id as stored now, in order; RecipientUnreachable
        when any has none, or the recipients do not fit one conversation."""
        if not 1 <= len(recipients) <= MAX_RECIPIENTS:
            raise RecipientUnreachable("slack:recipients")
        addresses: list[str] = []
        for person_id in recipients:
            person = self.store.get_person(person_id)
            address = None if person is None else slack_address(person)
            if address is None:
                raise RecipientUnreachable("slack:no_address")
            addresses.append(address)
        return addresses

    def _call(self, method: str, unreachable: frozenset[str], **params: str) -> dict[str, Any]:
        """Slack's answer to `method`; a refusal is `_failure` of its word, raised outside
        the handler so it carries no other exception (ruling T9-4)."""
        error = ""
        try:
            return self.client.call(method, **params)
        except SlackError as exc:
            error = exc.error
        raise _failure(error, unreachable)

    def send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None = None,
    ) -> Delivery:
        """One message to the conversation of the recipients' linked ids; its ref is
        `<channel>:<ts>`. A stored `conversation` is posted to only when Slack opens that
        same id for the recipients' ids now, so a ruling never reaches an id re-linked to
        someone else since its thread opened. Any exception but `RecipientUnreachable` and
        `TransportError` is TransportError("slack:<Type>"), carrying no other exception
        (ruling T9-4)."""
        failed = ""
        try:
            return self._send(recipients, rendered, key=key, conversation=conversation)
        except TransportError:
            raise
        except Exception as exc:
            failed = type(exc).__name__
        # Raised outside the handler, so it carries no other exception.
        raise TransportError(f"slack:{failed}")

    def _send(
        self,
        recipients: Sequence[str],
        rendered: Rendered,
        *,
        key: str,
        conversation: str | None,
    ) -> Delivery:
        users = ",".join(self._addresses(recipients))
        opened = self._call("conversations.open", _UNREACHABLE_OPEN, users=users)
        channel = _text(opened, "channel", "id")
        if channel is None:
            raise TransportError("slack:bad_response")
        if conversation is not None and channel != conversation:
            raise RecipientUnreachable("slack:conversation_changed")
        message = slack_message(rendered, key=key, buttons=self.buttons)
        posted = self._call("chat.postMessage", _UNREACHABLE_POST, channel=channel, **message)
        ts = _text(posted, "ts")
        if ts is None:
            # Slack said ok, so the message may be there: a retry, never unreachable.
            raise TransportError("slack:bad_response")
        threaded = len(recipients) > 1 or conversation is not None
        return Delivery(ref=f"{channel}:{ts}", conversation=channel if threaded else None)

    def delete(self, ref: str) -> bool:
        """Whether the message `ref` names is gone: True when deleted or already gone, False
        when Slack can never delete it or the ref names no message; a failure that may
        pass is a `TransportError`, and so, by its type alone, is any other exception
        (ruling T9-4)."""
        failed = ""
        try:
            return self._delete(ref)
        except TransportError:
            raise
        except Exception as exc:
            failed = type(exc).__name__
        # Raised outside the handler, so it carries no other exception.
        raise TransportError(f"slack:{failed}")

    def _delete(self, ref: str) -> bool:
        channel, _, ts = ref.rpartition(":")
        if not channel or not ts:
            return False
        error = ""
        try:
            self.client.call("chat.delete", channel=channel, ts=ts)
            return True
        except SlackError as exc:
            error = exc.error
        if error in _GONE:
            return True
        if error in _UNDELETABLE:
            return False
        # Raised outside the handler, so it carries no other exception.
        raise TransportError(f"slack:{error}")
