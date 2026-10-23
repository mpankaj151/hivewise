import pytest

from hivewise_core.models import Embedder, FakeEmbedder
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
