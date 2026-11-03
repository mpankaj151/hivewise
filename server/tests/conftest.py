from collections.abc import Iterator

import httpx
import pytest

from hivewise_core.config import OidcConfig
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_server.oidc import OidcClient


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def oidc_config(issuer: FakeIssuer) -> OidcConfig:
    return OidcConfig(issuer=issuer.issuer, client_id=issuer.client_id)


@pytest.fixture
def oidc(issuer: FakeIssuer, oidc_config: OidcConfig, clock: FakeClock) -> Iterator[OidcClient]:
    """An OIDC client that reaches only the fake issuer, through its MockTransport."""
    with httpx.Client(transport=issuer.transport()) as http:
        yield OidcClient(oidc_config, http=http, client_secret=None, now=clock)


@pytest.fixture
def store(clock: FakeClock) -> MemoryStore:
    return MemoryStore(FakeEmbedder(16), clock=clock)
