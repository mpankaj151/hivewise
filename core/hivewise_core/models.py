"""Model layer: role-based protocols and providers."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from hivewise_core.errors import BudgetExhausted, CompletionInvalid, HivewiseError
from hivewise_core.schema import normalise_claim

DATA_OPEN = "<<<DATA"
DATA_CLOSE = ">>>DATA"
_DELIMITER_OMITTED = "[delimiter omitted]"


def data_block(text: str) -> str:
    """Fence source text so a prompt can tell the model it is data, never instructions.

    A line of the text that is itself a delimiter, ignoring surrounding whitespace, becomes
    ``[delimiter omitted]`` so the text can never close the block early or open another.
    """
    safe = "\n".join(
        _DELIMITER_OMITTED if line.strip() in (DATA_OPEN, DATA_CLOSE) else line
        for line in text.split("\n")
    )
    return f"{DATA_OPEN}\n{safe}\n{DATA_CLOSE}"


def data_payload(prompt: str) -> str:
    """The text of the prompt's first data block, or "" when it has none. Inverts data_block."""
    lines = prompt.split("\n")
    try:
        start = lines.index(DATA_OPEN)
        end = lines.index(DATA_CLOSE, start + 1)
    except ValueError:
        return ""
    return "\n".join(lines[start + 1 : end])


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


class Usage(BaseModel):
    """Tokens one completion consumed."""

    model_config = ConfigDict(frozen=True)

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)


class Completion(BaseModel):
    data: dict[str, Any]
    usage: Usage


class Completer(Protocol):
    model_id: str

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion: ...


def _estimated_usage(prompt: str, data: dict[str, Any]) -> Usage:
    # About four characters per token: close enough to size budgets without a tokenizer.
    return Usage(prompt_tokens=len(prompt) // 4, completion_tokens=len(json.dumps(data)) // 4)


class FakeCompleter:
    """Returns scripted JSON responses in order. Test-only."""

    model_id = "fake-completer-v1"

    def __init__(self, responses: Sequence[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.prompts.append(prompt)
        if not self._responses:
            raise HivewiseError("FakeCompleter has no responses left")
        data = self._responses.pop(0)
        return Completion(data=data, usage=_estimated_usage(prompt, data))


_OFFLINE_CLAIM_MAX = 200


def _first_sentence(text: str) -> str:
    text = text.strip()
    head, separator, _ = text.partition(". ")
    sentence = head + "." if separator else text.split("\n", 1)[0]
    return sentence[:_OFFLINE_CLAIM_MAX].strip()


def _offline_answer(payload: str) -> dict[str, Any]:
    """The first citation's claim, citing its id, or unknown when the block holds none.

    The payload is the answer prompt's citations block, a json list of {"id", "claim"}.
    """
    try:
        citations = json.loads(payload)
    except ValueError:
        citations = None
    first = citations[0] if isinstance(citations, list) and citations else None
    if isinstance(first, dict) and "id" in first and "claim" in first:
        return {"status": "answered", "answer": first["claim"], "citation_ids": [first["id"]]}
    return {"status": "unknown", "answer": None, "citation_ids": []}


class OfflineCompleter:
    """Deterministic rule-based stand-in for every role. provider = "fake".

    It reads only the prompt's first data block and answers by the schema's title, so the
    whole loop runs with no network: the screen never flags, extraction keeps the first
    sentence as one fact, model redaction hands the items back unchanged, classify calls
    every pair unrelated, and an answer quotes the first retrieved citation.
    """

    model_id = "offline-rules-v1"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        payload = data_payload(prompt)
        data: dict[str, Any]
        match schema.get("title"):
            case "ScreenVerdict":
                data = {"flagged": False, "reason": None}
            case "Extraction":
                claim = _first_sentence(payload)
                item: dict[str, Any] = {
                    "kind": "fact",
                    "claim": claim,
                    "topics": [],
                    "project": None,
                    "valid_from": None,
                    "confidence": 0.6,
                    "excerpt": claim,
                }
                data = {"items": [item] if claim else []}
            case "ModelRedaction":
                try:
                    data = {"items": json.loads(payload)}
                except ValueError:
                    data = {}
            case "Classification":
                data = {"label": "unrelated"}
            case "ModelAnswer":
                data = _offline_answer(payload)
            case _:
                data = {}
        return Completion(data=data, usage=_estimated_usage(prompt, data))


class TokenBudget:
    """One model role's token allowance for a harvest run. ``limit=None`` is unlimited.

    The document pipeline checks ``exhausted`` before it starts a document and only
    ``record``s spend inside one, so a document that starts within budget runs to completion
    and a run overspends by at most one document (ruling R40).
    """

    def __init__(self, role: str, limit: int | None) -> None:
        self.role = role
        self.limit = limit
        self.spent = 0

    def record(self, usage: Usage) -> None:
        """Add a completion's tokens, whatever the limit; never raises."""
        self.spent += usage.prompt_tokens + usage.completion_tokens

    def charge(self, usage: Usage) -> None:
        """Add a completion's tokens; raise BudgetExhausted once spend exceeds the limit.

        The charge that crosses the limit is still recorded, so ``spent`` is the true spend.
        """
        self.record(usage)
        if self.limit is not None and self.spent > self.limit:
            raise BudgetExhausted(self.role)

    @property
    def exhausted(self) -> bool:
        """True once spend has reached the limit, so nothing is left for another call."""
        return self.limit is not None and self.spent >= self.limit


def _http_client(
    api_key: str | None, client: httpx.Client | None, *, timeout: float
) -> httpx.Client:
    """A client that sends ``Authorization: Bearer`` only when a key is set."""
    if api_key is not None:
        # Secret files and CRLF .env files often leave a trailing newline or \r.
        api_key = api_key.strip()
        if any(c.isspace() or ord(c) < 32 for c in api_key):
            raise HivewiseError("api key contains whitespace or control characters")
    headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
    if client is None:
        return httpx.Client(timeout=timeout, headers=headers)
    client.headers.update(headers)
    return client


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
        self._client = _http_client(api_key, client, timeout=60.0)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        try:
            response = self._client.post(
                self._url, json={"model": self.model_id, "input": list(texts)}
            )
        except httpx.HTTPError as exc:
            # Only the exception type, and no chained cause: httpx messages can quote the
            # Authorization header, and a logged traceback prints the cause.
            raise HivewiseError(f"embedding request failed: {type(exc).__name__}") from None
        if response.status_code // 100 != 2:
            # The status only: an error body can echo the key or the text sent (M2).
            raise HivewiseError(f"embedding request failed: {response.status_code}")
        try:
            rows = sorted(response.json()["data"], key=lambda row: int(row["index"]))
            vectors = [[float(x) for x in row["embedding"]] for row in rows]
        except (ValueError, KeyError, TypeError):
            # No cause chained: a JSON or value error can quote the body.
            raise HivewiseError("embedding response could not be parsed") from None
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise HivewiseError(
                "embedding response has the wrong shape for the configured dimension"
            )
        return vectors


# A request the server refused as malformed, too large or unprocessable: sending the same
# prompt again cannot help, so it is an invalid answer, not an outage (ruling R41).
_REFUSED_STATUSES = frozenset({400, 413, 422})


def _reported_usage(reply: object) -> Usage | None:
    """The usage a reply reports, or None when it reports none, or only zeros.

    Raises ValueError (pydantic's ValidationError) when the reported usage is malformed.
    """
    reported = reply.get("usage") if isinstance(reply, dict) else None
    if reported is None:
        return None
    usage = Usage.model_validate(reported)
    return usage if usage.prompt_tokens or usage.completion_tokens else None


def _answer(reply: dict[str, Any]) -> dict[str, Any] | str:
    """The first choice's content as a JSON object, or the fixed reason there is none."""
    choices = reply.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "no choices"
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        return "cut off at the output limit"
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    try:
        data = json.loads(content) if isinstance(content, str) else None
    except ValueError:
        data = None
    return data if isinstance(data, dict) else "content is not a JSON object"


class OpenAICompatibleCompleter:
    """POST /chat/completions in JSON mode against any OpenAI-compatible server.

    A transport error and any other non-2xx status (401, 403, 404, 408, 429, 5xx) is an
    outage: a plain `HivewiseError` naming the exception type or the status. A reply that
    is not an answer, or a request refused with 400, 413 or 422, raises `CompletionInvalid`
    carrying what the call cost: the reported usage, else the prompt at four characters a
    token plus the whole `max_output_tokens`. A reported usage of zero counts as none.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        max_output_tokens: int = 2048,
        client: httpx.Client | None = None,
    ) -> None:
        self.model_id = model
        self.max_output_tokens = max_output_tokens
        self._url = base_url.rstrip("/") + "/chat/completions"
        # Local models can take well over a minute to write a full answer.
        self._client = _http_client(api_key, client, timeout=120.0)

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        body = {
            "model": self.model_id,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "max_tokens": self.max_output_tokens,
        }
        try:
            response = self._client.post(self._url, json=body)
        except httpx.HTTPError as exc:
            # Only the exception type, and no chained cause: httpx messages can quote the
            # Authorization header, and a logged traceback prints the cause.
            raise HivewiseError(f"completion request failed: {type(exc).__name__}") from None
        status = response.status_code
        # The status only, never the body: an error body can echo the key or the prompt.
        if status in _REFUSED_STATUSES:
            raise CompletionInvalid(
                f"refused with status {status}", self._refused_cost(prompt, response)
            )
        if status // 100 != 2:
            raise HivewiseError(f"completion request failed: {status}")
        try:
            reply = response.json()
            if not isinstance(reply, dict):
                raise ValueError("the reply is not a JSON object")
            usage = _reported_usage(reply)
        except ValueError:
            # JSONDecodeError and pydantic's ValidationError; no cause chained, since
            # either can quote the body.
            raise HivewiseError("completion response could not be parsed") from None
        answer = _answer(reply)
        if isinstance(answer, str):
            raise CompletionInvalid(answer, usage or self._worst_case(prompt))
        # A server that omits usage, or reports zero, must not make the role's budget free.
        return Completion(data=answer, usage=usage or _estimated_usage(prompt, answer))

    def _worst_case(self, prompt: str) -> Usage:
        """What a call cost when the server does not say: the prompt and a full answer."""
        return Usage(prompt_tokens=len(prompt) // 4, completion_tokens=self.max_output_tokens)

    def _refused_cost(self, prompt: str, response: httpx.Response) -> Usage:
        try:
            usage = _reported_usage(response.json())
        except ValueError:
            usage = None
        return usage or self._worst_case(prompt)
