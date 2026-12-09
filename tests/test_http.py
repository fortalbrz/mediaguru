"""Tests for ``mediaguru.http.send``."""

from __future__ import annotations

import httpx
import pytest

from mediaguru import http as mhttp
from mediaguru.errors import PlatformError


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record backoff delays instead of sleeping."""
    calls: list[float] = []

    async def fake(delay: float) -> None:  # ruff: ignore[unused-async]
        calls.append(delay)

    monkeypatch.setattr(mhttp.asyncio, "sleep", fake)
    return calls


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_success_returns_response() -> None:
    async with client(lambda _r: httpx.Response(200, json={"a": 1})) as c:
        resp = await mhttp.send(c, "GET", "https://x.test/p")
    assert resp.json() == {"a": 1}


async def test_retries_5xx_with_exponential_backoff(sleeps: list[float]) -> None:
    codes = iter([503, 502, 200])
    async with client(lambda _r: httpx.Response(next(codes))) as c:
        resp = await mhttp.send(c, "GET", "https://x.test/p", retries=2)
    assert resp.status_code == 200
    assert sleeps == [0.5, 1.0]


async def test_gives_up_after_retries_and_marks_retryable(sleeps: list[float]) -> None:
    async with client(lambda _r: httpx.Response(500, text="boom")) as c:
        with pytest.raises(PlatformError) as ei:
            await mhttp.send(c, "GET", "https://x.test/p", retries=1)
    assert ei.value.status == 500
    assert ei.value.retryable
    assert len(sleeps) == 1


async def test_retry_after_header_is_honoured_and_capped(sleeps: list[float]) -> None:
    codes = iter([(429, "7"), (429, "999"), (200, "")])

    def handler(_r: httpx.Request) -> httpx.Response:
        code, ra = next(codes)
        return httpx.Response(code, headers={"retry-after": ra} if ra else {})

    async with client(handler) as c:
        await mhttp.send(c, "GET", "https://x.test/p", retries=2)
    assert sleeps == [7.0, 30.0]


@pytest.mark.parametrize("value", ["soon", "-5", "nan", "inf"])
async def test_bad_retry_after_falls_back_to_backoff(sleeps: list[float], value: str) -> None:
    codes = iter([429, 200])

    def handler(_r: httpx.Request) -> httpx.Response:
        code = next(codes)
        return httpx.Response(code, headers={"retry-after": value} if code == 429 else {})

    async with client(handler) as c:
        await mhttp.send(c, "GET", "https://x.test/p", retries=1)
    assert sleeps == [0.5]


async def test_non_idempotent_5xx_is_not_retried(sleeps: list[float]) -> None:
    calls = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        return httpx.Response(503)

    async with client(handler) as c:
        with pytest.raises(PlatformError):
            await mhttp.send(c, "POST", "https://x.test/p", retries=3, idempotent=False)
    assert len(calls) == 1
    assert not sleeps


async def test_non_idempotent_429_is_retried(sleeps: list[float]) -> None:
    codes = iter([429, 201])
    async with client(lambda _r: httpx.Response(next(codes))) as c:
        resp = await mhttp.send(c, "POST", "https://x.test/p", retries=2, idempotent=False)
    assert resp.status_code == 201
    assert len(sleeps) == 1


async def test_4xx_is_not_retried_and_not_retryable(sleeps: list[float]) -> None:
    async with client(lambda _r: httpx.Response(403, text="forbidden")) as c:
        with pytest.raises(PlatformError) as ei:
            await mhttp.send(c, "GET", "https://x.test/p", retries=3)
    assert ei.value.status == 403
    assert not ei.value.retryable
    assert not sleeps


async def test_network_error_retried_then_raised(sleeps: list[float]) -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-detail")

    async with client(handler) as c:
        with pytest.raises(PlatformError) as ei:
            await mhttp.send(c, "GET", "https://x.test/p", retries=1)
    assert ei.value.retryable
    assert "ConnectError" in str(ei.value)
    assert "secret-detail" not in str(ei.value)
    assert len(sleeps) == 1


async def test_network_error_not_retried_when_non_idempotent(sleeps: list[float]) -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("t")

    async with client(handler) as c:
        with pytest.raises(PlatformError):
            await mhttp.send(c, "POST", "https://x.test/p", retries=3, idempotent=False)
    assert not sleeps


async def test_errors_never_leak_query_string_or_headers() -> None:
    async with client(lambda _r: httpx.Response(400, text="bad " + "z" * 1000)) as c:
        with pytest.raises(PlatformError) as ei:
            await mhttp.send(
                c, "GET", "https://x.test/p?code=SECRETCODE", headers={"Authorization": "Bearer TOPSECRET"}
            )
    msg = str(ei.value)
    assert "SECRETCODE" not in msg
    assert "TOPSECRET" not in msg
    assert len(msg) < 450
