"""One HTTP helper for all platform calls: retries transient failures, never leaks secrets."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from mediaguru.errors import PlatformError

logger = logging.getLogger(__name__)

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_BODY_IN_ERROR = 300


async def send(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    retries: int = 2,
    idempotent: bool = True,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, retrying 429/5xx/network errors with backoff when it is safe to do so.

    Args:
        http: Shared async client.
        method: HTTP method.
        url: Absolute URL.
        retries: Extra attempts for transient failures.
        idempotent: False for calls that create something (no retry after the request may have been processed,
            except on 429 which is always safe).
        **kwargs: Passed to ``httpx`` (``headers``, ``json``, ``data``, ``files``, ``content``, ``params``).

    Returns:
        The successful (2xx/3xx) response.

    Raises:
        PlatformError: Non-success status or network failure after the retries; the message never contains
            request headers or tokens, and the response body is truncated.
    """  # noqa: E501
    attempt = 0
    while True:
        try:
            resp = await http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            if idempotent and attempt < retries:
                await _backoff(attempt, None)
                attempt += 1
                continue
            raise PlatformError(f"{method} {_host(url)} failed: {type(exc).__name__}", retryable=True) from exc  # noqa: TRY003
        if resp.status_code < 400:  # noqa: PLR2004
            return resp
        transient = resp.status_code in RETRY_STATUS
        if transient and attempt < retries and (idempotent or resp.status_code == 429):
            await _backoff(attempt, resp.headers.get("retry-after"))
            attempt += 1
            continue
        body = resp.text[:MAX_BODY_IN_ERROR].replace("\n", " ")
        raise PlatformError(  # noqa: TRY003
            f"{method} {_host(url)} -> HTTP {resp.status_code}: {body}",
            status=resp.status_code,
            retryable=transient,
        )


async def _backoff(attempt: int, retry_after: str | None) -> None:
    """Sleep before a retry (honours a numeric Retry-After, capped at 30 s)."""
    delay = 0.5 * 2**attempt
    if retry_after:
        try:
            parsed = float(retry_after)
        except ValueError:
            parsed = -1.0  # HTTP-date form is not supported: use the backoff
        if 0 <= parsed < float("inf"):
            delay = min(parsed, 30.0)
    logger.info("transient failure, retrying in %.1fs", delay)
    await asyncio.sleep(delay)


def _host(url: str) -> str:
    """Host and path without query string (queries can carry codes)."""
    return str(httpx.URL(url).copy_with(query=None))
