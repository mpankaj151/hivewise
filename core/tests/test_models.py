import httpx
import pytest

from hivewise_core.errors import HivewiseError
from hivewise_core.models import (
    Completer,
    Embedder,
    FakeCompleter,
    FakeEmbedder,
    OpenAICompatibleEmbedder,
)
from hivewise_core.ranking import cosine


def test_fake_embedder_is_deterministic_and_unit_length() -> None:
    e: Embedder = FakeEmbedder(dimension=16)
    [a], [b] = e.embed(["Deploys happen on Tuesday."]), e.embed(["deploys happen on tuesday"])
    assert a == b and len(a) == 16
    assert sum(x * x for x in a) == pytest.approx(1.0)
    assert e.model_id == "fake-hash-v1" and e.dimension == 16


def test_fake_embedder_similarity_tracks_word_overlap() -> None:
    e = FakeEmbedder(dimension=64)
    q, same, near, far = e.embed(
        [
            "retention is 30 days",
            "retention is 30 days",
            "retention is 90 days",
            "the cat sat on the mat",
        ]
    )
    assert cosine(q, same) > cosine(q, near) > cosine(q, far)


def test_fake_completer_returns_responses_in_order_then_fails() -> None:
    c: Completer = FakeCompleter([{"label": "duplicate"}, {"label": "contradicts"}])
    assert c.complete_json("p1", {"type": "object"}) == {"label": "duplicate"}
    assert c.complete_json("p2", {"type": "object"}) == {"label": "contradicts"}
    assert isinstance(c, FakeCompleter) and c.prompts == ["p1", "p2"]
    with pytest.raises(HivewiseError):
        c.complete_json("p3", {})


def test_openai_compatible_embedder_posts_and_orders_by_index() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["json"] = request.read()
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            },
        )

    e = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1",
        model="nomic-embed-text",
        dimension=2,
        api_key="k",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert e.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert seen["url"] == "http://llm.local/v1/embeddings" and seen["auth"] == "Bearer k"
    assert b'"input":["a","b"]' in bytes(seen["json"])  # type: ignore[arg-type]
    assert e.model_id == "nomic-embed-text" and e.dimension == 2


def test_openai_compatible_embedder_rejects_bad_status_and_dimension() -> None:
    bad = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1",
        model="m",
        dimension=3,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))
        ),
    )
    with pytest.raises(HivewiseError):
        bad.embed(["a"])
    short = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1",
        model="m",
        dimension=3,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})
            )
        ),
    )
    with pytest.raises(HivewiseError):
        short.embed(["a"])


def test_openai_compatible_embedder_wraps_transport_failures() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    e = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1",
        model="m",
        dimension=3,
        client=httpx.Client(transport=httpx.MockTransport(refuse)),
    )
    with pytest.raises(HivewiseError):
        e.embed(["a"])


def test_openai_compatible_embedder_wraps_unparseable_responses() -> None:
    e = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1",
        model="m",
        dimension=3,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text="not json"))
        ),
    )
    with pytest.raises(HivewiseError):
        e.embed(["a"])
