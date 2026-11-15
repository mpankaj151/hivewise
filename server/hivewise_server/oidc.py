"""The OIDC client: the issuer's discovery document and JWKS, token verification, and the
authorization-code flow with PKCE.

Every failure is an OidcError with a fixed reason, and its message is only that reason, never
token text or claims. A failure of verification or of the token endpoint also drops its cause,
since a PyJWT or pydantic message can quote a header or claim value and the token endpoint's
answer holds tokens; a discovery or JWKS failure keeps its cause, which concerns only the
issuer's public documents.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

import httpx
import jwt
from pydantic import BaseModel, ConfigDict, field_validator

from hivewise_core.config import OidcConfig
from hivewise_core.errors import HivewiseError
from hivewise_core.sanitize import one_line_safe

OidcReason = Literal["discovery", "jwks", "token", "nonce", "token_endpoint"]

# An unknown kid refetches the JWKS at most this often, counted from the previous such
# refetch: a flood of forged kids cannot make the server hammer the issuer.
JWKS_REFETCH_INTERVAL = timedelta(seconds=60)
# Clock skew tolerated on exp and iat.
LEEWAY_SECONDS = 30
REQUIRED_CLAIMS = ["exp", "iat", "sub", "aud", "iss"]

# Everything verification can raise on a token that is malformed, forged or misdirected.
_TOKEN_ERRORS = (jwt.exceptions.PyJWTError, KeyError, TypeError, ValueError)


class OidcError(HivewiseError):
    """An OIDC step failed. `reason` is a fixed word, and the message is only that."""

    def __init__(self, reason: OidcReason) -> None:
        super().__init__(f"oidc: {reason}")
        self.reason = reason


class Claims(BaseModel):
    """The verified claims sign-in reads. Every other claim is ignored."""

    model_config = ConfigDict(extra="ignore")

    sub: str
    email: str | None = None
    email_verified: bool | None = None
    name: str | None = None
    preferred_username: str | None = None
    nonce: str | None = None

    @field_validator("sub")
    @classmethod
    def _sub_survives_cleaning(cls, value: str) -> str:
        """The subject is the display name's last fallback, so it must still say something
        once made one safe line. The message names no value."""
        if not one_line_safe(value):
            raise ValueError("sub is empty")
        return value


class Discovery(BaseModel):
    """The parts of the issuer's OpenID Provider configuration the client uses."""

    model_config = ConfigDict(extra="ignore")

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


class OidcClient:
    """One issuer's client. Discovery is fetched once; the JWKS is cached and refetched only
    for an unknown kid, at most once per JWKS_REFETCH_INTERVAL by `now`."""

    def __init__(
        self,
        config: OidcConfig,
        *,
        http: httpx.Client,
        client_secret: str | None,
        now: Callable[[], datetime],
    ) -> None:
        self.config = config
        self._http = http
        self._client_secret = client_secret
        self._now = now
        self._discovery: Discovery | None = None
        self._jwks: jwt.PyJWKSet | None = None
        self._refetched_at: datetime | None = None

    def discovery(self) -> Discovery:
        """The issuer's configuration, which must name exactly the configured issuer."""
        if self._discovery is None:
            # OIDC Discovery 4: a trailing "/" on the issuer is dropped before the path.
            url = f"{self.config.issuer.rstrip('/')}/.well-known/openid-configuration"
            try:
                response = self._http.get(url)
                response.raise_for_status()
                document = Discovery.model_validate(response.json())
            except (httpx.HTTPError, ValueError) as exc:
                raise OidcError("discovery") from exc
            if document.issuer != self.config.issuer:
                raise OidcError("discovery")
            self._discovery = document
        return self._discovery

    def jwks(self) -> jwt.PyJWKSet:
        """The issuer's signing keys, fetched on first use and cached."""
        if self._jwks is None:
            self._jwks = self._fetch_jwks()
        return self._jwks

    def verify(self, token: str, *, audience: str | None = None) -> Claims:
        """The claims of a token the issuer signed for `audience`.

        `audience` defaults to `[oidc] audience`, else the client id: the audience of a bearer.
        The header's `alg` must be allowed, so `none` and `HS256` are refused before any key
        is looked up, and its `kid` must name a key in the JWKS. The PyJWK itself is the
        decode key, so an `alg` that does not match the key's type is refused as a token
        error rather than raising a bare TypeError.
        """
        expected = audience or self.config.audience or self.config.client_id
        try:
            header = jwt.get_unverified_header(token)
        except _TOKEN_ERRORS:
            raise OidcError("token") from None
        alg, kid = header.get("alg"), header.get("kid")
        if not isinstance(alg, str) or alg not in self.config.algorithms:
            raise OidcError("token")
        if not isinstance(kid, str) or not kid:
            raise OidcError("token")
        key = self._key(kid)
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=self.config.algorithms,
                audience=expected,
                issuer=self.config.issuer,
                options={"require": REQUIRED_CLAIMS},
                leeway=LEEWAY_SECONDS,
            )
            return Claims.model_validate(payload)
        except _TOKEN_ERRORS:
            raise OidcError("token") from None

    def authorization_url(
        self, *, redirect_uri: str, state: str, nonce: str, code_challenge: str
    ) -> str:
        """Where the browser goes to sign in: the authorization endpoint with the code-flow
        and PKCE parameters."""
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.config.client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(self.config.scopes),
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        endpoint = self.discovery().authorization_endpoint
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: str, nonce: str
    ) -> Claims:
        """The verified claims of the id token the token endpoint gives for `code`.

        The id token is verified for the client id whatever `[oidc] audience` says: an id
        token's `aud` is the client id (OIDC Core 3.1.3.7), while `[oidc] audience` names the
        audience of access tokens presented as bearers. Its `nonce` must be the expected one.
        """
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.config.client_id,
            "code_verifier": code_verifier,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        endpoint = self.discovery().token_endpoint
        try:
            response = self._http.post(endpoint, data=form)
            body = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            raise OidcError("token_endpoint") from None
        id_token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("token_endpoint")
        claims = self.verify(id_token, audience=self.config.client_id)
        if claims.nonce != nonce:
            raise OidcError("nonce")
        return claims

    def _fetch_jwks(self) -> jwt.PyJWKSet:
        jwks_uri = self.discovery().jwks_uri
        try:
            response = self._http.get(jwks_uri)
            response.raise_for_status()
            document = response.json()
            if not isinstance(document, dict):
                raise ValueError("the JWKS is not an object")
            return jwt.PyJWKSet.from_dict(document)
        except (httpx.HTTPError, jwt.exceptions.PyJWTError, ValueError) as exc:
            raise OidcError("jwks") from exc

    def _key(self, kid: str) -> jwt.PyJWK:
        """The JWKS key for `kid`, refetching the set once for an unknown kid unless the
        previous such refetch was within JWKS_REFETCH_INTERVAL."""
        try:
            return self.jwks()[kid]
        except KeyError:
            pass
        now = self._now()
        if self._refetched_at is not None and now - self._refetched_at < JWKS_REFETCH_INTERVAL:
            raise OidcError("token")
        self._refetched_at = now
        self._jwks = self._fetch_jwks()
        try:
            return self._jwks[kid]
        except KeyError:
            raise OidcError("token") from None


def pkce_pair() -> tuple[str, str]:
    """A fresh PKCE verifier and its S256 challenge (RFC 7636).

    The verifier is 43 characters of the unreserved set; the challenge is the unpadded
    base64url of the verifier's SHA-256.
    """
    verifier = secrets.token_urlsafe(32)
    return verifier, s256(verifier)


def s256(verifier: str) -> str:
    """The PKCE S256 challenge of `verifier` (RFC 7636): the unpadded base64url of its
    SHA-256."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
