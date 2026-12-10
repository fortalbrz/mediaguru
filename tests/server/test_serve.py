"""serve(): validation, lazy-import hints and a real waitress round trip."""

from __future__ import annotations

import dataclasses
import threading
from typing import Any

import httpx
import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.errors import ConfigError
from mediaguru.server import serve as serve_mod
from mediaguru.tokens import TokenStore
from tests.server import make_fake_mg

HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def mg(settings: Settings, authorized: TokenStore) -> MediaGuru:
    return make_fake_mg(settings, authorized)


@pytest.mark.parametrize(
    ("host", "expected"),
    [("127.0.0.1", True), ("::1", True), ("localhost", True), ("0.0.0.0", False), ("example.com", False)],
)
def test_is_loopback(host: str, expected: bool) -> None:
    assert serve_mod.is_loopback(host) is expected


def test_unknown_kind() -> None:
    with pytest.raises(ConfigError, match="unknown server kind"):
        serve_mod.serve("ftp")


def test_non_loopback_requires_api_key(settings: Settings, mg: MediaGuru) -> None:
    s = dataclasses.replace(settings, host="0.0.0.0")
    with pytest.raises(ConfigError, match="MEDIAGURU_API_KEY"):
        serve_mod.make_server("api", s, mg=mg)
    keyed = dataclasses.replace(s, env={**s.env, "MEDIAGURU_API_KEY": "k"})
    _, close = serve_mod.make_server("api", keyed, mg=mg, port=0)
    close()


@pytest.mark.parametrize("kind", ["api", "mcp"])
def test_missing_extra_gives_install_hint(kind: str, monkeypatch: pytest.MonkeyPatch, mg: MediaGuru) -> None:
    def boom(name: str) -> Any:
        raise ImportError("nope", name="fastapi")

    monkeypatch.setattr(serve_mod, "import_module", boom)
    with pytest.raises(ConfigError, match=rf"mediaguru\[{kind}\]"):
        serve_mod.make_server(kind, mg=mg)


def test_serve_runs_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeServer:
        effective_port = 1
        effective_host = "h"

        def run(self) -> None:
            calls.append("run")
            raise KeyboardInterrupt

    monkeypatch.setattr(serve_mod, "make_server", lambda *_a, **_k: (FakeServer(), lambda: calls.append("close")))
    serve_mod.serve("api")
    assert calls == ["run", "close"]


def test_serve_with_localhost_prints_configured_address(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: waitress returns a multi-socket server for 'localhost' without effective_host/port."""

    class MultiSocket:  # no effective_host / effective_port, like waitress.MultiSocketServer
        def run(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(serve_mod, "make_server", lambda *_a, **_k: (MultiSocket(), lambda: None))
    s = dataclasses.replace(settings, host="localhost", port=8123)
    serve_mod.serve("mcp", s)
    out = capsys.readouterr().out
    assert "starting MCP server at http://localhost:8123" in out
    assert "press Ctrl+C to stop." in out


def test_application_that_fails_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        class router:  # ruff: ignore[invalid-class-name]
            @staticmethod
            def lifespan_context(_: Any) -> Any:
                raise RuntimeError("startup failed")

    with pytest.raises(ConfigError, match="failed to start"):
        serve_mod._bridge(Broken())


def _run(kind: str, mg: MediaGuru, settings: Settings):
    server, close = serve_mod.make_server(kind, settings, mg=mg, port=0)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.effective_port}", close, thread


def test_waitress_serves_api(settings: Settings, mg: MediaGuru) -> None:
    base, close, thread = _run("api", mg, settings)
    try:
        assert httpx.get(f"{base}/health", timeout=10).json()["ok"] is True
        r = httpx.post(f"{base}/publish", data={"text": "over waitress", "platforms": "x"}, timeout=10)
        assert r.json()["ok"] is True
    finally:
        close()
        thread.join(timeout=30)
    assert not thread.is_alive()


def test_waitress_serves_mcp(settings: Settings, mg: MediaGuru) -> None:
    base, close, thread = _run("mcp", mg, settings)
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    try:
        assert httpx.post(f"{base}/mcp", json=init, headers=HEADERS, timeout=10).status_code == 200
        r = httpx.post(
            f"{base}/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=HEADERS, timeout=10
        )
        assert "publish_post" in r.text
        assert httpx.get(f"{base}/x/auth", timeout=10, follow_redirects=False).status_code == 302
    finally:
        close()
        thread.join(timeout=30)
