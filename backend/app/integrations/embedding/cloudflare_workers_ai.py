"""Cloudflare Workers AI embedding provider ([D1], specification §11).

Runs `@cf/baai/bge-small-en-v1.5` on Cloudflare: the same model the local provider
loads, hosted. The reason is cost, not quality. Embedding in-process forced the
worker to carry PyTorch and the weights (a 4 GiB instance, a ~40 s cold start), and
that cold start is why the worker had to keep one instance running around the clock.
Hosted, the worker is a small I/O service that can scale to zero.

Two settings keep the vectors in the space the stored ones already occupy:

* **CLS pooling.** sentence-transformers pools bge with the CLS token. Workers AI
  defaults to mean pooling for backward compatibility, and mean-pooled vectors are not
  comparable with CLS ones. `pooling` is sent on every request.
* **L2 normalisation.** The local provider normalises, and the pgvector HNSW index is
  built for cosine. Workers AI's output is normalised here rather than trusted to be.

The model accepts 512 tokens and truncates silently, as locally; the same rough
character budget logs a warning so a chunking regression stays visible.
"""

from __future__ import annotations

import math
from typing import Any

import httpx

from app.core.errors import NonRetryableProviderError, RetryableProviderError
from app.core.logging import get_logger
from app.integrations.embedding.provider import EmbeddingProvider, Vector
from app.integrations.http import shared_async_client

logger = get_logger(__name__)

API_BASE_URL = "https://api.cloudflare.com/client/v4"
# Workers AI takes at most 100 texts per bge request.
MAX_TEXTS_PER_REQUEST = 100
# bge-small's window, as in the local provider; ~4 characters per token.
MODEL_MAX_TOKENS = 512
_NON_RETRYABLE_STATUSES = {400, 401, 403, 404, 413, 422}


class CloudflareWorkersAIEmbeddingProvider(EmbeddingProvider):
    """Embeds text by calling a Workers AI embedding model over HTTPS."""

    name = "cloudflare"

    def __init__(
        self,
        *,
        account_id: str,
        api_token: str,
        model_id: str,
        dimension: int,
        cloudflare_model: str = "@cf/baai/bge-small-en-v1.5",
        pooling: str = "cls",
        batch_size: int = 32,
        timeout_seconds: float = 15.0,
        base_url: str = API_BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not account_id or not api_token:
            raise ValueError("Cloudflare embeddings need an account id and an API token")
        self._model_id = model_id
        self._dimension = dimension
        self._pooling = pooling
        self._batch_size = max(1, min(batch_size, MAX_TEXTS_PER_REQUEST))
        self._timeout = timeout_seconds
        self._url = f"{base_url.rstrip('/')}/accounts/{account_id}/ai/run/{cloudflare_model}"
        self._headers = {"Authorization": f"Bearer {api_token}"}
        # Injectable so tests supply a mock transport and never touch the network.
        self._client = client

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed_documents(self, texts: list[str]) -> list[Vector]:
        if not texts:
            return []
        vectors: list[Vector] = []
        for start in range(0, len(texts), self._batch_size):
            vectors.extend(await self._embed_batch(texts[start : start + self._batch_size]))
        return vectors

    async def embed_query(self, text: str) -> Vector:
        vectors = await self._embed_batch([text])
        return vectors[0]

    # ---------------------------------------------------------------- internals

    async def _embed_batch(self, texts: list[str]) -> list[Vector]:
        budget = MODEL_MAX_TOKENS * 4
        for index, text in enumerate(texts):
            if len(text) > budget:
                logger.warning(
                    "embedding_input_may_truncate",
                    index=index,
                    characters=len(text),
                    model_max_tokens=MODEL_MAX_TOKENS,
                )

        payload = {"text": texts, "pooling": self._pooling}
        client = self._client if self._client is not None else shared_async_client()
        try:
            response = await client.post(
                self._url, json=payload, headers=self._headers, timeout=self._timeout
            )
        except httpx.TimeoutException as exc:
            raise RetryableProviderError(f"Request timed out: {exc}", provider=self.name) from exc
        except httpx.HTTPError as exc:
            raise RetryableProviderError(f"Network failure: {exc}", provider=self.name) from exc

        if not response.is_success:
            raise self._error_for(response)

        try:
            body: dict[str, Any] = response.json()
            data = body["result"]["data"]
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableProviderError(
                "Workers AI returned a success status with an unreadable body",
                provider=self.name,
            ) from exc

        if not isinstance(data, list) or len(data) != len(texts):
            raise NonRetryableProviderError(
                f"Workers AI returned {len(data) if isinstance(data, list) else 'no'} "
                f"vectors for {len(texts)} texts",
                provider=self.name,
            )

        vectors = [_normalised([float(value) for value in vector]) for vector in data]
        if vectors and len(vectors[0]) != self._dimension:
            # [D1] forbids mixing vectors of different widths: fail rather than corrupt
            # the column.
            raise NonRetryableProviderError(
                f"Workers AI produced {len(vectors[0])}-dimensional vectors but "
                f"configuration expects {self._dimension}",
                provider=self.name,
            )
        return vectors

    def _error_for(self, response: httpx.Response) -> Exception:
        message = _error_message(response)
        status = response.status_code
        if status == 429:
            return RetryableProviderError(f"Rate limited: {message}", provider=self.name)
        if status in _NON_RETRYABLE_STATUSES:
            return NonRetryableProviderError(f"[{status}] {message}", provider=self.name)
        return RetryableProviderError(f"[{status}] {message}", provider=self.name)


def _normalised(vector: Vector) -> Vector:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0.0:
        return vector
    return [value / norm for value in vector]


def _error_message(response: httpx.Response) -> str:
    try:
        errors = response.json().get("errors") or []
        messages = [str(error.get("message", "")) for error in errors if isinstance(error, dict)]
        if messages:
            return "; ".join(messages)
    except (ValueError, AttributeError):
        pass
    return response.reason_phrase or "error"
