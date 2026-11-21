"""deploy/slack/manifest.json, the Slack app's manifest: it asks for the scopes the code
uses and no other, and points at the routes the server serves."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

from hivewise_core.config import SlackConfig
from hivewise_server.routes.slack import ROUTES
from hivewise_server.slack.app import BOT_SCOPES

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "deploy" / "slack" / "manifest.json"
PLACEHOLDER = "https://kb.example.com/"


def test_the_manifest_asks_for_the_scopes_the_code_uses_and_no_other() -> None:
    manifest = json.loads(MANIFEST.read_text())
    assert manifest["oauth_config"]["scopes"]["bot"] == list(BOT_SCOPES) == sorted(BOT_SCOPES)
    assert BOT_SCOPES == (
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
    assert manifest["settings"]["event_subscriptions"]["bot_events"] == ["app_mention"]


def test_the_manifest_points_at_the_routes_the_server_serves() -> None:
    text = MANIFEST.read_text()
    manifest = json.loads(text)
    [command] = manifest["features"]["slash_commands"]
    assert command["command"] == SlackConfig().command == "/kb"
    assert command["should_escape"] is False
    settings = manifest["settings"]
    urls = [
        command["url"],
        settings["event_subscriptions"]["request_url"],
        settings["interactivity"]["request_url"],
    ]
    assert [urlsplit(url).path for url in urls] == [
        "/slack/commands",
        "/slack/events",
        "/slack/interactions",
    ]
    served = {path for path, methods, _ in ROUTES if "POST" in methods}
    assert all(urlsplit(url).path in served for url in urls)
    assert all(url.startswith(PLACEHOLDER) for url in urls)
    assert settings["interactivity"]["is_enabled"] is True
    assert settings["socket_mode_enabled"] is False
    assert settings["org_deploy_enabled"] is False
    assert settings["token_rotation_enabled"] is False
    assert manifest["_metadata"] == {"major_version": 2, "minor_version": 1}
    # The app's direct messages (a button's reply, the private fallback, the notifier's
    # proposals) need the Messages tab; chat.postMessage refuses with messages_tab_disabled.
    assert manifest["features"]["app_home"] == {
        "home_tab_enabled": False,
        "messages_tab_enabled": True,
        "messages_tab_read_only_enabled": True,
    }
    assert manifest["display_information"]["name"] == "Hivewise"
    assert manifest["features"]["bot_user"] == {"display_name": "Hivewise", "always_online": True}
    assert command["description"] == "Ask the knowledge base, or link your account"
    assert command["usage_hint"] == "<question> | link <code>"
    holds_a_token = "xox" in text
    holds_a_secret = "secret" in text.casefold()
    assert not holds_a_token
    assert not holds_a_secret
