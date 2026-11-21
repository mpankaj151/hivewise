"""The Slack app's state and its one check of every request: Slack's `v0` signature over the
raw body, under the signing secret, with a timestamp inside five minutes of the server's clock.

Only `kb server` opens the app (`open_slack_app`, from `main.run`): `kb worker` opens the same
server context, verifies nothing, and holds neither the signing secret nor a second client.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from hivewise_core.config import Config, SlackConfig
from hivewise_core.errors import ConfigError
from hivewise_core.slack import SlackClient, SlackError, open_slack, request_signature

# How far a request's timestamp may be from the server's clock, either way, before it is
# refused as a possible replay (Slack's own rule: five minutes).
MAX_SKEW = timedelta(minutes=5)
# How many event ids `first_delivery` keeps: Slack retries a delivery three times within
# about six minutes, far fewer events than this for one team.
SEEN_EVENTS = 2048
# A request timestamp: 1 to 12 ASCII digits (`[0-9]` is ASCII only; `str.isdigit` would take
# fullwidth digits and superscripts). Used with `re.fullmatch`; linear, no nested quantifier.
_TIMESTAMP = r"[0-9]{1,12}"
# Every bot scope the app's code uses, sorted: the manifest is pinned to it.
BOT_SCOPES: tuple[str, ...] = (
    "app_mentions:read",
    "channels:history",
    "channels:read",
    "chat:write",
    "commands",
    "groups:history",
    "groups:read",
    "im:write",
    "mpim:write",
    "users:read",
)

logger = logging.getLogger("hivewise_server")


@dataclass
class SlackApp:
    """The open Slack app: its client, `[slack]`, and the signing secret (never in a repr)."""

    client: SlackClient
    config: SlackConfig
    signing_secret: bytes = field(repr=False)
    _seen: OrderedDict[str, None] = field(default_factory=OrderedDict, init=False, repr=False)

    def first_delivery(self, event_id: str) -> bool:
        """True the first time `event_id` is seen, False after. Only the last SEEN_EVENTS ids
        are kept: past that, the oldest is dropped."""
        if event_id in self._seen:
            return False
        self._seen[event_id] = None
        if len(self._seen) > SEEN_EVENTS:
            self._seen.popitem(last=False)
        return True

    def close(self) -> None:
        """Close the client."""
        self.client.close()


def verified(
    secret: bytes, *, timestamp: str | None, signature: str | None, body: bytes, now: datetime
) -> bool:
    """Whether Slack signed `body` under `secret` at `timestamp`, within MAX_SKEW of `now`.

    False unless the timestamp is 1 to 12 ASCII digits (checked before any `int()`), within
    MAX_SKEW either way, and the signature is ASCII and equal, by `hmac.compare_digest`, to
    `request_signature` of the timestamp and body. Never raises."""
    if timestamp is None or signature is None:
        return False
    if re.fullmatch(_TIMESTAMP, timestamp) is None:
        return False
    if abs(now.timestamp() - int(timestamp)) > MAX_SKEW.total_seconds():
        return False
    if not signature.isascii():
        return False
    expected = request_signature(secret, timestamp, body)
    return hmac.compare_digest(signature.encode("ascii"), expected.encode("ascii"))


def open_slack_app(config: Config, *, client: httpx.Client | None = None) -> SlackApp | None:
    """The Slack app `[slack]` turns on; None without `[slack]` or with `app = false`.

    In this order: `[server] public_url` must be https (Slack calls only https, and the link
    page shows a secret); the variable `[slack] signing_secret_env` names must be set and not
    blank; then the Slack client opens, last, so nothing is opened before a refusal. Each
    ConfigError names a section or a variable, never a value."""
    slack = config.slack
    if slack is None or not slack.app:
        return None
    if config.server is None or not config.server.public_url.startswith("https://"):
        raise ConfigError("[server] public_url must be https for the Slack app")
    name = slack.signing_secret_env
    secret = os.environ.get(name)
    if not secret or not secret.strip():
        raise ConfigError(f"{name} is not set")
    return SlackApp(
        client=open_slack(slack, client=client),
        config=slack,
        signing_secret=secret.encode("utf-8"),
    )


def same_workspace(app: SlackApp, team_id: str) -> bool:
    """Whether `team_id` is the workspace the app's token belongs to (`auth.test`, asked once
    per client). A failed `auth.test` is logged by its word and answers False."""
    try:
        return team_id == app.client.identity().team_id
    except SlackError as exc:
        logger.warning("slack auth.test: %s", exc.error)
        return False
