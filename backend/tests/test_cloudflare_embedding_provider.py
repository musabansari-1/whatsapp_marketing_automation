"""Cloudflare Workers AI embedding provider tests ([D1], specification §11).

A mock transport stands in for the Workers AI API, so the contract — request shape,
batching, normalisation, dimension checking, error classification — is tested
without the network.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable

import httpx
import pytest

from app.core.errors import NonRetryableProviderError, RetryableProviderError
from app.integrations.embedding.cloudflare_workers_ai import (
    CloudflareWorkersAIEmbeddingProvider,
)

Handler = Callable[[httpx.Request], httpx.Response]


def vectors_response(count: int, *, dimension: int = 4, value: float = 2.0) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "success": True,
            "result": {"shape": [count, dimension], "data": [[value] * dimension] * count},
        },
    )


def provider_with(
    handler: Handler, *, dimension: int = 4, batch_size: int = 32
) -> CloudflareWorkersAIEmbeddingProvider:
    return CloudflareWorkersAIEmbeddingProvider(
        account_id="acct",
        api_token="secret-token",
        model_id="BAAI/bge-small-en-v1.5",
        dimension=dimension,
        batch_size=batch_size,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


class TestCloudflareEmbeddingProvider:
    @pytest.mark.asyncio
    async def test_request_names_the_model_and_asks_for_cls_pooling(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return vectors_response(2)

        await provider_with(handler).embed_documents(["one", "two"])

        request = seen[0]
        assert request.url.path == "/client/v4/accounts/acct/ai/run/@cf/baai/bge-small-en-v1.5"
        assert request.headers["Authorization"] == "Bearer secret-token"
        assert json.loads(request.content) == {"text": ["one", "two"], "pooling": "cls"}

    @pytest.mark.asyncio
    async def test_vectors_are_normalised(self) -> None:
        vector = await provider_with(lambda _: vectors_response(1)).embed_query("question")

        assert len(vector) == 4
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0)

    @pytest.mark.asyncio
    async def test_documents_are_sent_in_batches(self) -> None:
        sizes: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            count = len(json.loads(request.content)["text"])
            sizes.append(count)
            return vectors_response(count)

        vectors = await provider_with(handler, batch_size=2).embed_documents(["a", "b", "c"])

        assert sizes == [2, 1]
        assert len(vectors) == 3

    @pytest.mark.asyncio
    async def test_no_documents_means_no_request(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("no request expected")

        assert await provider_with(handler).embed_documents([]) == []

    @pytest.mark.asyncio
    async def test_a_dimension_mismatch_is_not_retried(self) -> None:
        provider = provider_with(lambda _: vectors_response(1, dimension=8))

        with pytest.raises(NonRetryableProviderError, match="8-dimensional"):
            await provider.embed_query("question")

    @pytest.mark.asyncio
    async def test_a_vector_count_mismatch_is_not_retried(self) -> None:
        provider = provider_with(lambda _: vectors_response(1))

        with pytest.raises(NonRetryableProviderError, match="1 vectors for 2 texts"):
            await provider.embed_documents(["a", "b"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "error"),
        [
            (429, RetryableProviderError),
            (500, RetryableProviderError),
            (503, RetryableProviderError),
            (400, NonRetryableProviderError),
            (401, NonRetryableProviderError),
            (403, NonRetryableProviderError),
        ],
    )
    async def test_http_errors_are_classified(self, status: int, error: type[Exception]) -> None:
        response = httpx.Response(
            status, json={"success": False, "errors": [{"message": "Authentication error"}]}
        )
        provider = provider_with(lambda _: response)

        with pytest.raises(error, match=str(status) if status != 429 else "Rate limited"):
            await provider.embed_query("question")

    @pytest.mark.asyncio
    async def test_a_timeout_is_retryable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        with pytest.raises(RetryableProviderError, match="timed out"):
            await provider_with(handler).embed_query("question")

    @pytest.mark.asyncio
    async def test_an_unreadable_body_is_not_retried(self) -> None:
        provider = provider_with(lambda _: httpx.Response(200, text="not json"))

        with pytest.raises(NonRetryableProviderError, match="unreadable"):
            await provider.embed_query("question")

    def test_credentials_are_required(self) -> None:
        with pytest.raises(ValueError, match="account id"):
            CloudflareWorkersAIEmbeddingProvider(
                account_id="", api_token="t", model_id="m", dimension=4
            )
