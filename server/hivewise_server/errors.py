"""How a failure reaches a remote caller: an HTTP status and a JSON body, or a tool error.

A not-found and a not-authorised answer alike, so a caller cannot learn whether an id
exists. A body names an exception type or a fixed word; only a refused argument (the 400
class) also carries its message, so a body reader maps a bad body to BodyInvalid first and no
field value is echoed. Anything unexpected is logged by type, never by message.
"""

from __future__ import annotations

import logging

from pydantic import ValidationError
from starlette.responses import JSONResponse

from hivewise_core.errors import (
    BudgetExhausted,
    CandidateError,
    ConfigError,
    HivewiseError,
    NotAuthorised,
    NotFound,
    RedactionError,
    RulingBlocked,
    StoreError,
)
from hivewise_server.oidc import OidcError
from hivewise_server.principals import Forbidden, OnBehalfOfRejected, Unauthenticated

logger = logging.getLogger("hivewise_server")


class ContentTypeError(HivewiseError):
    """A body that is not `application/json`."""

    def __init__(self) -> None:
        super().__init__("content_type")


class BodyTooLarge(HivewiseError):
    """A request body larger than the server reads."""

    def __init__(self) -> None:
        super().__init__("body_too_large")


class BodyInvalid(HivewiseError):
    """A body that is not JSON or does not validate. It never carries the validator's
    message, which quotes the input."""

    def __init__(self) -> None:
        super().__init__("ValidationError")


# The refused arguments: their message says what was wrong, and is the 400 body's detail.
_REFUSED = (ValueError, RedactionError, CandidateError, RulingBlocked, OidcError)


def http_error(exc: Exception) -> tuple[int, dict[str, str]]:
    """The status and JSON body `exc` is answered with."""
    if isinstance(exc, NotFound | NotAuthorised):
        return 404, {"error": "not found"}
    if isinstance(exc, OnBehalfOfRejected):
        return 401, {"error": "on_behalf_of_rejected"}
    if isinstance(exc, Unauthenticated):
        return 401, {"error": "unauthenticated"}
    if isinstance(exc, Forbidden):
        return 403, {"error": exc.reason}
    if isinstance(exc, ContentTypeError):
        return 415, {"error": "content_type"}
    if isinstance(exc, BodyTooLarge):
        return 413, {"error": "body_too_large"}
    # Ahead of the ValueError row it is a subclass of: pydantic's message quotes the input.
    if isinstance(exc, BodyInvalid | ValidationError):
        return 400, {"error": "ValidationError"}
    if isinstance(exc, _REFUSED):
        return 400, {"error": type(exc).__name__, "detail": str(exc)}
    if isinstance(exc, BudgetExhausted):
        return 503, {"error": "BudgetExhausted"}
    if isinstance(exc, StoreError):
        return 409, {"error": "StoreError"}
    if isinstance(exc, ConfigError):
        return 500, {"error": "ConfigError"}
    logger.error("request failed: %s", type(exc).__name__)
    return 500, {"error": "InternalError"}


def tool_error(exc: Exception) -> str:
    """The text an MCP tool raises as ToolError for `exc`; the SDK sends it as
    `Error executing tool <tool>: <text>`."""
    if isinstance(exc, NotFound | NotAuthorised):
        return "not found"
    if isinstance(exc, ValidationError):
        return "ValidationError"
    if isinstance(exc, _REFUSED):
        return str(exc)
    return type(exc).__name__


def json_error(exc: Exception) -> JSONResponse:
    """`exc` as the JSON response `http_error` maps it to."""
    status, body = http_error(exc)
    return JSONResponse(body, status_code=status)
