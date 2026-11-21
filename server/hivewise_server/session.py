"""Sealed values: a JSON payload signed with HMAC-SHA256 under the session secret.

The session cookie, the sign-in state, the enrol page's form value, an on-behalf-of grant,
the CLI sign-in's short-lived code, the review page's form value and the Slack link code are
each sealed for one purpose, and a value unseals only for the purpose it was sealed for, so
none passes as another. Pure: the caller passes the secret and the time.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Literal

Purpose = Literal["session", "oidc", "enrol", "obo", "cli", "review", "slack"]

# The cookie holding the signed-in person's sealed session.
SESSION_COOKIE = "hw_session"
# The cookie holding a sign-in's sealed state, nonce, PKCE verifier and next path.
OIDC_COOKIE = "hw_oidc"


def _mac(secret: bytes, encoded: str) -> str:
    return hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()


def seal(
    payload: Mapping[str, Any], *, secret: bytes, now: datetime, ttl: timedelta, purpose: Purpose
) -> str:
    """`payload` with its purpose and expiry, as unpadded base64url JSON, a ".", and the
    hex HMAC-SHA256 of that text under `secret`. The purpose and expiry overwrite any the
    payload names."""
    body = {**payload, "purpose": purpose, "exp": int((now + ttl).timestamp())}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{encoded}.{_mac(secret, encoded)}"


def unseal(text: str, *, secret: bytes, now: datetime, purpose: Purpose) -> dict[str, Any] | None:
    """The sealed object, its `purpose` and `exp` included, or None: for a bad shape, a wrong
    MAC, an `exp` at or before `now`, or a purpose other than `purpose`."""
    encoded, dot, mac = text.partition(".")
    if not dot or not encoded.isascii():
        return None
    if not hmac.compare_digest(mac.encode("utf-8"), _mac(secret, encoded).encode("ascii")):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (binascii.Error, ValueError):  # JSONDecodeError and UnicodeDecodeError included
        return None
    if not isinstance(body, dict) or body.get("purpose") != purpose:
        return None
    exp = body.get("exp")
    if type(exp) is not int or exp <= now.timestamp():
        return None
    return body
