"""`kb server`: open the server's context and serve its app with uvicorn."""

from __future__ import annotations

from pathlib import Path

import uvicorn

from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.slack.app import open_slack_app


def run(directory: Path, *, host: str | None = None, port: int | None = None) -> None:
    """Serve the server whose kb.toml is in `directory` until it is stopped, then close its
    context: the Slack app, the store and the issuer client.

    The Slack app is opened here, and only here, right after the context: a ConfigError from
    it (an http public URL, an unset signing secret or bot token) closes the context, and
    `kb server` reports it and exits.

    The address is resolved once, `[server]`'s unless given, and passed both to uvicorn and to
    the app, which allows it as a Host. Access logs are off: they would print paths with
    their query strings, and the audit log is the record.
    """
    ctx = ServerContext.open(directory)
    try:
        ctx.slack = open_slack_app(ctx.config)
        host = host or ctx.server.host
        port = port or ctx.server.port
        app = build_app(ctx, host=host, port=port)
        uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)
    finally:
        ctx.close()
