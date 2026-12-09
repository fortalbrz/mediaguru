"""Live checks of the REST API and MCP servers (``mediaguru.server.serve``) on loopback.

Each server is started in a daemon thread on an ephemeral port (waitress cannot be stopped cleanly, so the
threads end with the test process) and uses the real token store. Needs the extras (``uv sync --extra all``) and
the client credentials of the platform under test; publishing tests also need an authorized token. The
``redirect_uri`` is kept at the registered ``public_url`` value, so the redirects are asserted against exactly what
the developer console holds; they are **never followed**.

Cost: the publish tests create one text post per server and platform (X bills per post), all deleted afterwards;
texts are unique and contain no URLs. Run: ``uv run pytest -m live --no-cov -s tests/live/test_live_servers.py``.
"""

from __future__ import annotations

import dataclasses
import json
import os
import socket
import threading
import time
import warnings
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from mediaguru import MediaGuru
from mediaguru.errors import ConfigError
from mediaguru.models import PostResult
from tests.live.conftest import NO_CREDITS_MARK, Cleanup, require_credentials, require_platform

pytestmark = pytest.mark.live

STARTUP_TIMEOUT = 30.0
PROVIDER_HOSTS = {"x": "x.com", "linkedin": "www.linkedin.com"}
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class Server:
    """A running loopback server."""

    def __init__(self, kind: str, base_url: str, headers: dict[str, str]) -> None:
        """Describe a started server.

        Args:
            kind: ``"api"`` or ``"mcp"``.
            base_url: ``http://127.0.0.1:<port>``.
            headers: Extra headers (bearer API key when configured).
        """
        self.kind = kind
        self.base_url = base_url
        self.headers = headers

    def client(self) -> httpx.Client:
        """A client that never follows redirects."""
        return httpx.Client(base_url=self.base_url, headers=self.headers, timeout=60.0, follow_redirects=False)


def _free_port() -> int:
    """Ask the OS for an unused loopback port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(base_url: str, failure: list[BaseException], thread: threading.Thread) -> None:
    """Block until the server answers any HTTP request on ``/health``, or fail/skip."""
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if failure:
            exc = failure[0]
            if isinstance(exc, ConfigError):
                pytest.skip(f"server cannot start: {exc}")
            pytest.fail(f"server thread crashed: {type(exc).__name__}: {exc}")
        if not thread.is_alive():
            pytest.fail("server thread ended before answering")
        try:
            httpx.get(f"{base_url}/health", timeout=2.0)
        except httpx.TransportError:
            time.sleep(0.2)
        else:
            return
    pytest.fail(f"server did not answer within {STARTUP_TIMEOUT:.0f}s")


@pytest.fixture(scope="module", params=["api", "mcp"])
def server(request: pytest.FixtureRequest, live_mg: MediaGuru) -> Server:
    """Start ``serve(kind)`` in a daemon thread on an ephemeral port, sharing the real token store."""
    kind: str = request.param
    for module in ("waitress", "a2wsgi", "fastapi" if kind == "api" else "fastmcp"):
        pytest.importorskip(module, reason=f"install the extra: uv sync --extra {kind}")
    from mediaguru.server.serve import serve

    port = _free_port()
    settings = dataclasses.replace(live_mg.settings, host="127.0.0.1", port=port)  # public_url stays registered
    mg = MediaGuru(settings, store=live_mg.store)
    failure: list[BaseException] = []

    def run() -> None:
        try:
            serve(kind, settings, mg=mg)
        except BaseException as exc:  # reported by the starter
            failure.append(exc)

    thread = threading.Thread(target=run, name=f"live-{kind}", daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    _wait_ready(base_url, failure, thread)
    key = os.environ.get("MEDIAGURU_API_KEY", "")
    return Server(kind, base_url, {"Authorization": f"Bearer {key}"} if key else {})


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_auth_route_redirects_to_provider(server: Server, live_mg: MediaGuru, platform: str) -> None:
    """``/<platform>/auth`` redirects (not followed) to the provider with the registered redirect URI."""
    require_credentials(live_mg, platform)
    with server.client() as http:
        response = http.get(f"/{platform}/auth")
    assert response.status_code in {302, 303, 307}, response.status_code
    target = urlsplit(response.headers["location"])
    query = {k: v[0] for k, v in parse_qs(target.query).items()}
    assert target.netloc == PROVIDER_HOSTS[platform]
    assert query["redirect_uri"] == live_mg.settings.redirect_uri(platform)
    assert query["response_type"] == "code"
    assert query["state"]
    assert query["client_id"] == live_mg.settings.credentials(platform).client_id


def test_health_and_status(server: Server, live_mg: MediaGuru) -> None:
    """``/health`` and ``/status`` answer, and ``/status`` never leaks a token (API server only)."""
    if server.kind != "api":
        pytest.skip("REST routes only")
    with server.client() as http:
        health = http.get("/health")
        status = http.get("/status")
    assert health.status_code == 200
    assert status.status_code == 200
    body = status.json()
    assert isinstance(body, dict)
    for platform in ("x", "linkedin"):
        token = live_mg.store.get(platform)
        if token is not None:
            assert token.access_token not in status.text
            assert not token.refresh_token or token.refresh_token not in status.text


def _rpc(http: httpx.Client, method: str, params: dict[str, Any], request_id: int | None = 1) -> dict[str, Any]:
    """One JSON-RPC call to the stateless MCP endpoint (JSON responses)."""
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        payload["id"] = request_id
    response = http.post("/mcp", json=payload, headers=MCP_HEADERS, follow_redirects=True)
    assert response.status_code in {200, 202}, response.status_code
    return response.json() if response.content else {}


def test_mcp_initialize_and_list_tools(server: Server) -> None:
    """A real ``initialize`` + ``tools/list`` round trip through waitress."""
    if server.kind != "mcp":
        pytest.skip("MCP only")
    with server.client() as http:
        init = _rpc(
            http,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "mediaguru-live", "version": "0"},
            },
        )
        assert "serverInfo" in init["result"]
        _rpc(http, "notifications/initialized", {}, request_id=None)
        tools = _rpc(http, "tools/list", {}, request_id=2)["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"publish_post", "status"} <= names


def _extract_results(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Find the per-platform result list in a REST body or an MCP tool result."""
    result = payload.get("result", payload)
    data = result.get("structuredContent") or result
    if "results" not in data and result.get("content"):
        data = json.loads(result["content"][0]["text"])
    if "results" not in data and isinstance(data.get("result"), dict):
        data = data["result"]  # FastMCP wraps non-object returns as {"result": ...}
    return list(data["results"])


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_publish_text_through_server(
    server: Server, live_mg: MediaGuru, cleanup: Cleanup, unique_text: str, platform: str
) -> None:
    """A text post made through the server's own publish entry point succeeds and is deleted."""
    require_platform(live_mg, platform)
    with server.client() as http:
        if server.kind == "api":
            response = http.post("/publish", data={"text": unique_text, "platforms": platform})
            assert response.status_code == 200, response.status_code
            results = _extract_results(response.json())
        else:
            _rpc(
                http,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "mediaguru-live", "version": "0"},
                },
            )
            tools = _rpc(http, "tools/list", {}, request_id=2)["result"]["tools"]
            schema = next(t for t in tools if t["name"] == "publish_post")["inputSchema"]["properties"]
            if "platforms" not in schema:
                pytest.skip("publish_post has no 'platforms' argument; refusing to publish to every platform")
            is_text = schema["platforms"].get("type") == "string"
            args: dict[str, Any] = {"text": unique_text, "platforms": platform if is_text else [platform]}
            call = _rpc(http, "tools/call", {"name": "publish_post", "arguments": args}, request_id=3)
            assert "error" not in call, call.get("error")
            results = _extract_results(call)
    for r in results:  # track first: delete even when an assertion below fails
        if r.get("id"):
            cleanup.track(PostResult(str(r.get("platform", platform)), ok=True, id=str(r["id"])))
    if platform == "x" and any(NO_CREDITS_MARK in str(r.get("error", "")) for r in results):
        warnings.warn("X credits depleted (HTTP 402): counted as passed", stacklevel=1)
        return
    assert [r for r in results if r.get("ok")], f"server reported no success: {[r.get('error') for r in results]}"
    assert all(r.get("id") for r in results if r.get("ok"))
