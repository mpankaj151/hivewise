"""The readers of what Slack posts, each run only on a body whose signature verified.

Each reader never raises, and answers None for anything that is not exactly what it reads:
a body that is not UTF-8, not the form or JSON Slack sends, nested or sized past the limits
every route keeps, or holding an id that does not fully match its pattern. Every pattern is a
pinned module constant, linear with no nested quantifier (ruling R7-1), and used with
`re.fullmatch`.
"""

from __future__ import annotations

import json
import re
from typing import Any, TypeGuard
from urllib.parse import parse_qs

from pydantic import BaseModel, ConfigDict

from hivewise_core.identities import SLACK_USER_ID
from hivewise_server.routes import MAX_JSON_DEPTH, MAX_JSON_NODES, json_shape

# A channel, a direct message or a private group's id.
SLACK_CONVERSATION_ID = r"^[CDG][A-Z0-9]{1,20}$"
# A workspace's (T) or an Enterprise Grid organisation's (E) id.
SLACK_TEAM_ID = r"^[TE][A-Z0-9]{1,20}$"
# A message's ts: seconds, a dot, and the fraction.
SLACK_TS = r"^[0-9]{1,12}\.[0-9]{1,6}$"
# An Events API delivery's event_id.
SLACK_EVENT_ID = r"^[A-Za-z0-9]{1,64}$"
# The longest url_verification challenge answered.
CHALLENGE_MAX = 256
# The longest button value read: the longest the app sends (Block Kit's limit).
ACTION_VALUE_MAX = 2000


class Command(BaseModel):
    """A slash command: who typed it, in which workspace and conversation, and its text."""

    model_config = ConfigDict(frozen=True)

    team_id: str
    user_id: str
    channel_id: str
    text: str


class UrlVerification(BaseModel):
    """Slack's check of the events URL: the challenge to echo."""

    model_config = ConfigDict(frozen=True)

    challenge: str


class Mention(BaseModel):
    """An `app_mention` by a person: the delivery's id, the workspace, who wrote it, where,
    its ts, the thread it is in (when Slack says so), and its text."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    team_id: str
    user: str
    channel: str
    ts: str
    thread_ts: str | None
    text: str


class BlockAction(BaseModel):
    """A pressed button: the workspace, who pressed it, the conversation of its message, and
    its value."""

    model_config = ConfigDict(frozen=True)

    team_id: str
    user: str
    channel: str
    value: str


def _matches(value: object, pattern: str) -> TypeGuard[str]:
    """Whether `value` is a string `pattern` fully matches."""
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _form(body: bytes) -> dict[str, str] | None:
    """A UTF-8 URL-encoded form, each field's last value; None when not UTF-8."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        posted = parse_qs(text, keep_blank_values=True)
    except ValueError:
        return None
    return {name: values[-1] for name, values in posted.items()}


def _json_object(raw: str | bytes) -> dict[str, Any] | None:
    """A JSON object within MAX_JSON_DEPTH and MAX_JSON_NODES; None for anything else."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = json.loads(text)
    except (ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError included
        return None
    depth, values = json_shape(data)
    if depth > MAX_JSON_DEPTH or values > MAX_JSON_NODES or not isinstance(data, dict):
        return None
    return data


def read_command(body: bytes) -> Command | None:
    """A slash command's form: its `team_id`, `user_id` and `channel_id` each fully one id,
    and its `text` ("" when absent)."""
    form = _form(body)
    if form is None:
        return None
    team_id, user_id, channel_id = (form.get(k) for k in ("team_id", "user_id", "channel_id"))
    if not (
        _matches(team_id, SLACK_TEAM_ID)
        and _matches(user_id, SLACK_USER_ID)
        and _matches(channel_id, SLACK_CONVERSATION_ID)
    ):
        return None
    return Command(
        team_id=team_id, user_id=user_id, channel_id=channel_id, text=form.get("text", "")
    )


def read_event(body: bytes) -> UrlVerification | Mention | None:
    """An Events API body: Slack's URL check, or a person's `app_mention` in a channel or
    private group (a bot's, or any message with a subtype, is none)."""
    data = _json_object(body)
    if data is None:
        return None
    kind = data.get("type")
    if kind == "url_verification":
        challenge = data.get("challenge")
        if isinstance(challenge, str) and 1 <= len(challenge) <= CHALLENGE_MAX:
            return UrlVerification(challenge=challenge)
        return None
    if kind != "event_callback":
        return None
    event = data.get("event")
    if not isinstance(event, dict) or event.get("type") != "app_mention":
        return None
    if "bot_id" in event or "subtype" in event:
        return None
    user, channel, ts, text = (event.get(k) for k in ("user", "channel", "ts", "text"))
    thread_ts = event.get("thread_ts")
    event_id, team_id = data.get("event_id"), data.get("team_id")
    if not (
        _matches(user, SLACK_USER_ID)
        and _matches(channel, SLACK_CONVERSATION_ID)
        and channel[0] in "CG"
        and _matches(ts, SLACK_TS)
        and isinstance(text, str)
        and ("thread_ts" not in event or _matches(thread_ts, SLACK_TS))
        and _matches(event_id, SLACK_EVENT_ID)
        and _matches(team_id, SLACK_TEAM_ID)
    ):
        return None
    return Mention(
        event_id=event_id,
        team_id=team_id,
        user=user,
        channel=channel,
        ts=ts,
        thread_ts=thread_ts if isinstance(thread_ts, str) else None,
        text=text,
    )


def read_block_action(body: bytes) -> BlockAction | None:
    """A pressed button's form: its `payload` a `block_actions` JSON whose user, workspace
    (`user.team_id`, or `team.id` without one) and message conversation are each fully one
    id, and whose first action's value is 1 to ACTION_VALUE_MAX characters."""
    form = _form(body)
    raw = None if form is None else form.get("payload")
    payload = None if raw is None else _json_object(raw)
    if payload is None or payload.get("type") != "block_actions":
        return None
    user, team, container, actions = (
        payload.get(k) for k in ("user", "team", "container", "actions")
    )
    if not isinstance(user, dict) or not isinstance(container, dict):
        return None
    team_id = user.get("team_id")
    if team_id is None and isinstance(team, dict):
        team_id = team.get("id")
    user_id, channel = user.get("id"), container.get("channel_id")
    if not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
        return None
    value = actions[0].get("value")
    if not (
        _matches(team_id, SLACK_TEAM_ID)
        and _matches(user_id, SLACK_USER_ID)
        and _matches(channel, SLACK_CONVERSATION_ID)
        and isinstance(value, str)
        and 1 <= len(value) <= ACTION_VALUE_MAX
    ):
        return None
    return BlockAction(team_id=team_id, user=user_id, channel=channel, value=value)
