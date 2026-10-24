"""Model layer: role-based protocols and providers."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from typing import Any, Protocol

import httpx

from hivewise_core.errors import HivewiseError
from hivewise_core.schema import normalise_claim


class Embedder(Protocol):
    model_id: str
    dimension: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FakeEmbedder:
    """Deterministic hashed bag-of-words embedding. Offline, dependency-free, test-only."""

    model_id = "fake-hash-v1"

    def __init__(self, dimension: int = 64) -> None:
        self.dimension = dimension

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimension
            for token in normalise_claim(text).split():
                bucket = int(hashlib.sha256(token.encode()).hexdigest(), 16) % self.dimension
                vector[bucket] += 1.0
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            vectors.append([x / norm for x in vector])
        return vectors


class Completer(Protocol):
    model_id: str

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]: ...


class FakeCompleter:
    """Returns scripted JSON responses in order. Test-only."""

    model_id = "fake-completer-v1"

    def __init__(self, responses: Sequence[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.prompts.append(prompt)
        if not self._responses:
            raise HivewiseError("FakeCompleter has no responses left")
        return self._responses.pop(0)


class OpenAICompatibleEmbedder:
    """POST /embeddings against any OpenAI-compatible server, including Ollama and vLLM."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        dimension: int,
        api_key: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.model_id = model
        self.dimension = dimension
        self._url = base_url.rstrip("/") + "/embeddings"
        if api_key is not None:
            # Secret files and CRLF .env files often leave a trailing newline or \r.
            api_key = api_key.strip()
            if any(c.isspace() or ord(c) < 32 for c in api_key):
                raise HivewiseError("api key contains whitespace or control characters")
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.Client(timeout=60.0, headers=headers)
        if client is not None and api_key:
            self._client.headers["authorization"] = f"Bearer {api_key}"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        try:
            response = self._client.post(
                self._url, json={"model": self.model_id, "input": list(texts)}
            )
        except httpx.HTTPError as exc:
            # Only the exception type: httpx messages can quote the Authorization header.
            raise HivewiseError(f"embedding request failed: {type(exc).__name__}") from exc
        if response.status_code // 100 != 2:
            raise HivewiseError(
                f"embedding request failed: {response.status_code} {response.text[:200]}"
            )
        try:
            rows = sorted(response.json()["data"], key=lambda row: int(row["index"]))
            vectors = [[float(x) for x in row["embedding"]] for row in rows]
        except (ValueError, KeyError, TypeError) as exc:
            raise HivewiseError("embedding response could not be parsed") from exc
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise HivewiseError(
                "embedding response has the wrong shape for the configured dimension"
            )
        return vectors
