"""`kb server`: open the server's context and serve its app with uvicorn."""

from __future__ import annotations

from pathlib import Path

import uvicorn

from hivewise_server.app import build_app
from hivewise_server.context import ServerContext


def run(directory: Path, *, host: str | None = None, port: int | None = None) -> None:
    """Serve the server whose kb.toml is in `directory` until it is stopped, then close its
    store.

    The address is resolved once, `[server]`'s unless given, and passed both to uvicorn and to
    the app, which allows it as a Host. Access logs are off: they would print paths with
    their query strings, and the audit log is the record.
    """
    ctx = ServerContext.open(directory)
    try:
        host = host or ctx.server.host
        port = port or ctx.server.port
        app = build_app(ctx, host=host, port=port)
        uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)
    finally:
        ctx.close()
