import base64
import hashlib
import string
import warnings
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.testclient import TestClient

from hivewise_core.config import OidcConfig
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_server.oidc import OidcClient, OidcError, pkce_pair
from hivewise_server.testing_issuer import issuer_app

REDIRECT_URI = "https://kb.test/auth/callback"


def _client(
    issuer: FakeIssuer, config: OidcConfig, clock: FakeClock, *, client_secret: str | None = None
) -> OidcClient:
    """An OidcClient built as the `oidc` fixture builds it, over another config or secret."""
    return OidcClient(
        config,
        http=httpx.Client(transport=issuer.transport()),
        client_secret=client_secret,
        now=clock,
    )


def _last_token_form(issuer: FakeIssuer) -> dict[str, str]:
    """The fields of the last request to the token endpoint, which must be a form."""
    request = [r for r in issuer.requests if r.method == "POST"][-1]
    assert request.url == f"{issuer.issuer}/token"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    fields = parse_qs(request.content.decode(), strict_parsing=True)
    assert all(len(values) == 1 for values in fields.values())
    return {name: values[0] for name, values in fields.items()}


def _claims(issuer: FakeIssuer) -> dict[str, object]:
    """Claims the issuer would sign for sub-1, for a token built outside it."""
    now = datetime.now(UTC)
    return {
        "iss": issuer.issuer,
        "sub": "sub-1",
        "aud": issuer.client_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=1)).timestamp()),
    }


def _forged(issuer: FakeIssuer, bad: str) -> str:
    """A token the issuer's client must refuse, the one way `bad` names."""
    match bad:
        case "issuer":
            return issuer.token("sub-1", issuer="https://other.test")
        case "audience":
            return issuer.token("sub-1", audience="other")
        case "expired":
            # Past the 30-second leeway.
            return issuer.token("sub-1", expires_in=-120)
        case "no_exp":
            # Signed with the issuer's own key, but it would never expire.
            return issuer.token("sub-1", without=["exp"])
        case "kid":
            return issuer.token("sub-1", kid="k9")
        case "none":
            return issuer.token("sub-1", algorithm="none")
        case "hs256":
            with warnings.catch_warnings():
                # A six-byte HMAC key is short on purpose: this token must never verify.
                warnings.simplefilter("ignore", jwt.InsecureKeyLengthWarning)
                return jwt.encode(
                    _claims(issuer), "secret", algorithm="HS256", headers={"kid": "k1"}
                )
        case "alg_mismatch":
            # ES256 is allowed by default, but k1 is the issuer's RSA key.
            key = ec.generate_private_key(ec.SECP256R1())
            return jwt.encode(_claims(issuer), key, algorithm="ES256", headers={"kid": "k1"})
        case "garbage":
            return "not.a.jwt"
    raise AssertionError(bad)


def test_verify_accepts_the_issuers_token_and_reads_its_claims(
    oidc: OidcClient, issuer: FakeIssuer
) -> None:
    claims = oidc.verify(issuer.token("sub-1", email="a@example.test", name="Alice"))
    assert (claims.sub, claims.email, claims.name) == ("sub-1", "a@example.test", "Alice")
    assert claims.email_verified is True
    # A claim the issuer leaves out is None, never a default that grants anything.
    bare = oidc.verify(issuer.token("sub-2", email="b@example.test", email_verified=None))
    assert (bare.email, bare.email_verified, bare.name) == ("b@example.test", None, None)
    # Ten seconds past its exp is within the 30-second leeway.
    assert oidc.verify(issuer.token("sub-3", expires_in=-10)).sub == "sub-3"


@pytest.mark.parametrize(
    "bad",
    ["issuer", "audience", "expired", "no_exp", "kid", "none", "hs256", "alg_mismatch", "garbage"],
)
def test_verify_refuses_foreign_expired_and_unsigned_tokens(
    oidc: OidcClient, issuer: FakeIssuer, bad: str
) -> None:  # Review Focus 5
    token = _forged(issuer, bad)
    with pytest.raises(OidcError) as e:
        oidc.verify(token)
    assert e.value.reason == "token"
    assert str(e.value) == "oidc: token"
    assert not any(part in str(e.value) for part in token.split(".") if part)
    if bad in ("none", "hs256", "garbage"):
        # Refused on the header alone, before any key is looked up.
        assert issuer.requests == []
    # The positive control: the same client accepts the issuer's own token.
    assert oidc.verify(issuer.token("sub-1")).sub == "sub-1"


def test_jwks_rotation_is_picked_up_once_per_minute(
    oidc: OidcClient, issuer: FakeIssuer, clock: FakeClock
) -> None:
    jwks_uri = f"{issuer.issuer}/jwks"
    assert oidc.verify(issuer.token("sub-1")).sub == "sub-1"
    fetched = len(issuer.requests)
    # The first load does not start the refetch window: a new kid refetches at once.
    issuer.rotate("k2")
    assert oidc.verify(issuer.token("sub-2")).sub == "sub-2"
    assert len(issuer.requests) == fetched + 1 and issuer.requests[-1].url == jwks_uri
    # Within 60 seconds of that refetch an unknown kid fails without another.
    forged = issuer.token("sub-3", kid="k3")
    clock.tick(seconds=59)
    with pytest.raises(OidcError) as e:
        oidc.verify(forged)
    assert e.value.reason == "token" and len(issuer.requests) == fetched + 1
    # The old key was dropped from the set: a k1 token is unknown too.
    with pytest.raises(OidcError):
        oidc.verify(issuer.token("sub-1", kid="k1"))
    assert len(issuer.requests) == fetched + 1
    # Once the window has passed, the next unknown kid refetches once, and still fails.
    clock.tick(seconds=2)
    with pytest.raises(OidcError) as e:
        oidc.verify(forged)
    assert e.value.reason == "token" and len(issuer.requests) == fetched + 2
    assert issuer.requests[-1].url == jwks_uri
    # The known kid needs no fetch.
    assert oidc.verify(issuer.token("sub-2")).sub == "sub-2"
    assert len(issuer.requests) == fetched + 2


def test_discovery_must_name_the_configured_issuer(
    issuer: FakeIssuer, oidc_config: OidcConfig, clock: FakeClock
) -> None:
    # The positive control: the issuer's own document names it, and is fetched once.
    honest = _client(issuer, oidc_config, clock)
    assert honest.discovery().issuer == issuer.issuer
    assert honest.discovery().token_endpoint == f"{issuer.issuer}/token"
    assert [r.url for r in issuer.requests] == [f"{issuer.issuer}/.well-known/openid-configuration"]

    def foreign(request: httpx.Request) -> httpx.Response:
        # A document at the configured URL that names another issuer.
        return httpx.Response(200, json=issuer.discovery() | {"issuer": "https://other.test"})

    tricked = OidcClient(
        oidc_config,
        http=httpx.Client(transport=httpx.MockTransport(foreign)),
        client_secret=None,
        now=clock,
    )
    for _ in range(2):  # a refused document is not cached
        with pytest.raises(OidcError) as e:
            tricked.discovery()
        assert e.value.reason == "discovery" and str(e.value) == "oidc: discovery"
    # Nothing verifies through it, the issuer's own token included.
    with pytest.raises(OidcError) as e:
        tricked.verify(issuer.token("sub-1"))
    assert e.value.reason == "discovery"
    # The match is exact: a configured issuer with a trailing "/" fetches the same document,
    # which names the issuer without one.
    slashed = _client(issuer, oidc_config.model_copy(update={"issuer": f"{issuer.issuer}/"}), clock)
    with pytest.raises(OidcError) as e:
        slashed.discovery()
    assert e.value.reason == "discovery"
    assert issuer.requests[-1].url == f"{issuer.issuer}/.well-known/openid-configuration"


def test_exchange_code_posts_pkce_and_checks_the_nonce(
    oidc: OidcClient, issuer: FakeIssuer, oidc_config: OidcConfig, clock: FakeClock
) -> None:
    verifier, _ = pkce_pair()
    code = issuer.grant("sub-1", nonce="n1", email="a@example.test")
    claims = oidc.exchange_code(code, redirect_uri=REDIRECT_URI, code_verifier=verifier, nonce="n1")
    assert (claims.sub, claims.email, claims.nonce) == ("sub-1", "a@example.test", "n1")
    assert _last_token_form(issuer) == {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": issuer.client_id,
        "code_verifier": verifier,
    }
    # A code is exchanged once.
    with pytest.raises(OidcError) as e:
        oidc.exchange_code(code, redirect_uri=REDIRECT_URI, code_verifier=verifier, nonce="n1")
    assert e.value.reason == "token_endpoint"

    # A configured client secret is posted with the form.
    secret = "synthetic-client-secret"
    confidential = _client(issuer, oidc_config, clock, client_secret=secret)
    code = issuer.grant("sub-1", nonce="n1")
    claims = confidential.exchange_code(
        code, redirect_uri=REDIRECT_URI, code_verifier=verifier, nonce="n1"
    )
    assert claims.sub == "sub-1"
    form = _last_token_form(issuer)
    assert form.pop("client_secret") == secret
    assert form == {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": issuer.client_id,
        "code_verifier": verifier,
    }

    # An id token carrying another nonce, or none, is refused.
    for granted in ({"nonce": "n2"}, {}):
        code = issuer.grant("sub-1", **granted)
        with pytest.raises(OidcError) as e:
            oidc.exchange_code(code, redirect_uri=REDIRECT_URI, code_verifier=verifier, nonce="n1")
        assert e.value.reason == "nonce" and str(e.value) == "oidc: nonce"
    # An unknown code is the token endpoint's refusal.
    with pytest.raises(OidcError) as e:
        oidc.exchange_code(
            "unknown-code", redirect_uri=REDIRECT_URI, code_verifier=verifier, nonce="n1"
        )
    assert e.value.reason == "token_endpoint" and str(e.value) == "oidc: token_endpoint"


def test_an_api_audience_applies_to_bearers_and_never_to_the_id_token(
    issuer: FakeIssuer, oidc_config: OidcConfig, clock: FakeClock
) -> None:
    api = _client(issuer, oidc_config.model_copy(update={"audience": "api://hivewise"}), clock)
    assert api.verify(issuer.token("sub-1", audience="api://hivewise")).sub == "sub-1"
    with pytest.raises(OidcError) as e:
        api.verify(issuer.token("sub-1"))
    assert e.value.reason == "token"
    verifier, _ = pkce_pair()
    claims = api.exchange_code(
        issuer.grant("sub-1", nonce="n1"),
        redirect_uri=REDIRECT_URI,
        code_verifier=verifier,
        nonce="n1",
    )
    assert claims.sub == "sub-1"
    with pytest.raises(OidcError) as e:
        api.exchange_code(
            issuer.grant("sub-1", nonce="n1", audience="api://hivewise"),
            redirect_uri=REDIRECT_URI,
            code_verifier=verifier,
            nonce="n1",
        )
    assert e.value.reason == "token"


def test_authorization_url_carries_pkce_state_and_nonce(oidc: OidcClient) -> None:
    verifier, challenge = pkce_pair()
    url = oidc.authorization_url(
        redirect_uri=REDIRECT_URI, state="st-1", nonce="n1", code_challenge=challenge
    )
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://issuer.test/authorize"
    query = parse_qs(parts.query, strict_parsing=True)
    assert query == {
        "response_type": ["code"],
        "client_id": ["hivewise-test"],
        "redirect_uri": [REDIRECT_URI],
        "scope": ["openid email profile"],
        "state": ["st-1"],
        "nonce": ["n1"],
        "code_challenge": [challenge],
        "code_challenge_method": ["S256"],
    }
    # RFC 7636: 43 to 128 unreserved characters, and the S256 challenge unpadded.
    assert 43 <= len(verifier) <= 128
    assert set(verifier) <= set(string.ascii_letters + string.digits + "-._~")
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert "=" not in challenge
    assert pkce_pair()[0] != verifier


def test_the_issuer_app_serves_discovery_jwks_grants_and_tokens() -> None:
    """The fake issuer over HTTP, as the compose-e2e job serves it: each answer is the one
    `FakeIssuer.handle` gives for the issuer's own URL, under whatever Host it is asked."""
    issuer = FakeIssuer("http://fake-issuer:9000", client_id="hivewise-e2e")
    app = issuer_app(issuer)
    with TestClient(app) as client:  # Host "testserver"
        discovery = client.get("/.well-known/openid-configuration")
        assert discovery.status_code == 200, discovery.text
        assert discovery.json() == issuer.discovery()
        assert discovery.json()["issuer"] == "http://fake-issuer:9000"
        jwks = client.get("/jwks")
        assert jwks.status_code == 200, jwks.text
        [key] = jwks.json()["keys"]
        verifying = jwt.PyJWKSet.from_dict(jwks.json())[key["kid"]]

        minted = client.post("/mint", json={"sub": "s", "email": "s@example.test"})
        assert minted.status_code == 200, minted.text
        claims = jwt.decode(
            minted.json()["token"],
            verifying,
            algorithms=["RS256"],
            audience="hivewise-e2e",
            issuer="http://fake-issuer:9000",
        )
        assert (claims["sub"], claims["email"], claims["email_verified"]) == (
            "s",
            "s@example.test",
            True,
        )

        granted = client.post("/grant", json={"sub": "s", "nonce": "n-1", "name": "S"})
        assert granted.status_code == 200, granted.text
        code = granted.json()["code"]
        exchanged = client.post("/token", data={"grant_type": "authorization_code", "code": code})
        assert exchanged.status_code == 200, exchanged.text
        id_token = jwt.decode(
            exchanged.json()["id_token"],
            verifying,
            algorithms=["RS256"],
            audience="hivewise-e2e",
            issuer="http://fake-issuer:9000",
        )
        assert (id_token["sub"], id_token["nonce"], id_token["name"]) == ("s", "n-1", "S")
        # The code is spent, and a body that is not the route's is refused.
        spent = client.post("/token", data={"grant_type": "authorization_code", "code": code})
        assert (spent.status_code, spent.json()) == (400, {"error": "invalid_grant"})
        assert client.post("/grant", json={"sub": "s"}).status_code == 400
        assert client.post("/mint", content=b"not json").status_code == 400
        assert client.get("/authorize").status_code == 404
    # Another Host is answered alike: the issuer's URL, never the request's, is matched.
    for base_url in ("http://127.0.0.1:9000", "http://localhost:9000"):
        with TestClient(app, base_url=base_url) as other:
            answered = other.get("/.well-known/openid-configuration")
            assert answered.json()["issuer"] == "http://fake-issuer:9000"
