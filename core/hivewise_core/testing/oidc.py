"""An offline OIDC issuer for tests: locally generated RSA keys, a local JWKS, and an
httpx.MockTransport serving discovery, the JWKS and the token endpoint. Never a network call.

PyJWT is imported inside the methods that need it: hivewise-core does not depend on it, and
the dev group installs it (through hivewise-server) for the tests that use this issuer.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa


def _signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeIssuer:
    """An OIDC issuer at `issuer` signing RS256 id tokens for `client_id` under key `kid`."""

    def __init__(
        self,
        issuer: str = "https://issuer.test",
        *,
        client_id: str = "hivewise-test",
        kid: str = "k1",
    ) -> None:
        self.issuer = issuer
        self.client_id = client_id
        self.kid = kid
        self._key = _signing_key()
        # Authorization code -> the (sub, token kwargs) its one exchange mints an id token from.
        self._grants: dict[str, tuple[str, dict[str, Any]]] = {}
        # Every request the transport answered, in order.
        self.requests: list[httpx.Request] = []

    def jwks(self) -> dict[str, Any]:
        """The JWKS: the current public key only."""
        from jwt.algorithms import RSAAlgorithm

        public = RSAAlgorithm.to_jwk(self._key.public_key(), as_dict=True)
        return {"keys": [public | {"kid": self.kid, "alg": "RS256", "use": "sig"}]}

    def discovery(self) -> dict[str, Any]:
        """The OpenID Provider configuration document."""
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/jwks",
            "response_types_supported": ["code"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }

    def token(
        self,
        sub: str,
        *,
        email: str | None = None,
        email_verified: bool | None = True,
        name: str | None = None,
        nonce: str | None = None,
        audience: str | None = None,
        issuer: str | None = None,
        expires_in: int = 3600,
        now: datetime | None = None,
        kid: str | None = None,
        algorithm: str = "RS256",
        extra: dict[str, Any] | None = None,
        without: Sequence[str] = (),
    ) -> str:
        """An id token for `sub`, signed with the current key.

        `email_verified` is a claim only beside an email, and only when not None. `now` is
        the wall clock by default, never a FakeClock, because PyJWT checks `exp` and `iat`
        against real time. The `issuer`, `audience`, `kid` and `algorithm` overrides forge
        tokens the client must refuse; `algorithm="none"` leaves the token unsigned, and
        `without` names claims to leave out.
        """
        import jwt

        issued = now if now is not None else datetime.now(UTC)
        claims: dict[str, Any] = {
            "iss": issuer if issuer is not None else self.issuer,
            "sub": sub,
            "aud": audience if audience is not None else self.client_id,
            "iat": int(issued.timestamp()),
            "exp": int((issued + timedelta(seconds=expires_in)).timestamp()),
        }
        if email is not None:
            claims["email"] = email
            if email_verified is not None:
                claims["email_verified"] = email_verified
        if name is not None:
            claims["name"] = name
        if nonce is not None:
            claims["nonce"] = nonce
        claims |= extra or {}
        for name in without:
            claims.pop(name, None)
        headers = {"kid": kid if kid is not None else self.kid}
        if algorithm == "none":
            # PyJWT's "none" algorithm takes no key; its annotation leaves None out.
            return jwt.encode(claims, key=None, algorithm="none", headers=headers)  # type: ignore[arg-type]
        return jwt.encode(claims, self._key, algorithm=algorithm, headers=headers)

    def grant(self, sub: str, **token_kwargs: Any) -> str:
        """An authorization code the token endpoint exchanges once for
        `token(sub, **token_kwargs)`."""
        code = secrets.token_urlsafe(16)
        self._grants[code] = (sub, token_kwargs)
        return code

    def rotate(self, kid: str) -> None:
        """Sign with a new key under `kid`; the old key leaves the JWKS."""
        self._key = _signing_key()
        self.kid = kid

    def transport(self) -> httpx.MockTransport:
        """A transport answering the discovery, JWKS and token endpoints, recording each
        request in `requests`; anything else is 404."""
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url.copy_with(query=None, fragment=None))
        if request.method == "GET" and url == f"{self.issuer}/.well-known/openid-configuration":
            return httpx.Response(200, json=self.discovery())
        if request.method == "GET" and url == f"{self.issuer}/jwks":
            return httpx.Response(200, json=self.jwks())
        if request.method == "POST" and url == f"{self.issuer}/token":
            return self._exchange(dict(parse_qsl(request.content.decode())))
        return httpx.Response(404, json={"error": "not_found"})

    # Public, so the HTTP wrapper `hivewise_server.testing_issuer` answers through it.
    handle = _handle

    def _exchange(self, form: dict[str, str]) -> httpx.Response:
        """A known code's one id token; any other code is `invalid_grant`."""
        granted = self._grants.pop(form.get("code", ""), None)
        if granted is None:
            return httpx.Response(400, json={"error": "invalid_grant"})
        sub, token_kwargs = granted
        id_token = self.token(sub, **token_kwargs)
        return httpx.Response(
            200, json={"id_token": id_token, "access_token": "fake", "token_type": "Bearer"}
        )
