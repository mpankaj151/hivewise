"""/healthz answers a probe sent to a pod IP: the kubelet's probes name the pod's address, or
the Service's name, in the Host header, never the server's public URL. The app is built as
server/tests/test_server_app.py builds it, through the `client` fixture of conftest.py."""

import pytest
from starlette.testclient import TestClient


@pytest.mark.parametrize("host", ["10.42.0.7:8787", "hivewise-server:8787", "[fd00::7]:8787"])
def test_healthz_answers_whatever_the_host(client: TestClient, host: str) -> None:
    answer = client.get("/healthz", headers={"host": host})
    assert answer.status_code == 200 and answer.json() == {"ok": True}
