"""``run_server_auth``: the OAuth redirect is served by the FastAPI server (started on demand or reused)."""

from __future__ import annotations

import socket
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.errors import AuthError, ConfigError
from mediaguru.oauth import run_local_auth, run_server_auth
from mediaguru.server.serve import make_server
from tests.server import make_fake_mg

if TYPE_CHECKING:
    from mediaguru.tokens import TokenStore


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def forced(settings: Settings) -> Settings:
    url = f"http://127.0.0.1:{free_port()}/oauth/x/callback"
    return replace(settings, env={**settings.env, "X_AUTHORIZED_REDIRECT_URL": url})


def health(origin: str) -> httpx.Response:
    return httpx.get(f"{origin}/health", timeout=2)


def browser(url: str, *, code: str = "c") -> None:
    """Stand-in for the user's browser: start the flow, then follow the provider's redirect back."""

    def go() -> None:
        with httpx.Client(follow_redirects=False, timeout=5) as c:
            assert c.get(url).status_code == 302
            c.get(url, params={"code": code, "state": "st-x"})

    threading.Thread(target=go, daemon=True).start()


async def test_starts_the_server_when_none_is_running_and_stops_it(forced: Settings, store: TokenStore) -> None:
    mg = make_fake_mg(forced, store)
    origin = forced.redirect_uri("x").rsplit("/oauth", 1)[0]
    token = await run_local_auth(mg, "x", open_browser=False, timeout=20, on_url=browser)  # dispatches to the server
    assert token.access_token == "SECRET-ACCESS"
    stored = store.get("x")
    assert stored is not None
    assert stored.access_token == "SECRET-ACCESS"
    with pytest.raises(httpx.TransportError):  # the server we started is gone again
        health(origin)


async def test_reuses_a_running_server_and_leaves_it_running(forced: Settings, store: TokenStore) -> None:
    server_mg = make_fake_mg(forced, store)
    server, close = make_server(
        "api", forced, mg=server_mg, port=int(forced.redirect_uri("x").split(":")[2].split("/")[0])
    )
    threading.Thread(target=server.run, daemon=True).start()
    try:
        cli = MediaGuru(forced, store=store)  # a different process in real life: only shares tokens.json
        token = await run_server_auth(cli, "x", open_browser=False, timeout=20, on_url=browser)
        assert token.access_token == "SECRET-ACCESS"
        origin = forced.redirect_uri("x").rsplit("/oauth", 1)[0]
        assert health(origin).json()["ok"] is True  # still running
    finally:
        close()


async def test_times_out_when_nobody_approves(forced: Settings, store: TokenStore) -> None:
    with pytest.raises(AuthError, match="timed out"):
        await run_server_auth(make_fake_mg(forced, store), "x", open_browser=False, timeout=1)


async def test_remote_redirect_url_is_refused_with_a_hint(settings: Settings, store: TokenStore) -> None:
    remote = replace(settings, env={**settings.env, "X_AUTHORIZED_REDIRECT_URL": "https://example.com/x/auth"})
    with pytest.raises(ConfigError, match=r"example\.com"):
        await run_server_auth(make_fake_mg(remote, store), "x", open_browser=False, timeout=1)


async def test_missing_credentials_fail_before_any_server_starts(forced: Settings, store: TokenStore) -> None:
    env = {k: v for k, v in forced.env.items() if k != "X_CLIENT_ID"}
    with pytest.raises(ConfigError, match="X_CLIENT_ID"):
        await run_server_auth(make_fake_mg(replace(forced, env=env), store), "x", open_browser=False, timeout=1)


async def test_busy_port_taken_by_another_program_is_a_config_error(forced: Settings, store: TokenStore) -> None:
    port = int(forced.redirect_uri("x").split(":")[2].split("/")[0])
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", port))
        blocker.listen()
        with pytest.raises(ConfigError):
            await run_server_auth(make_fake_mg(forced, store), "x", open_browser=False, timeout=1)


async def test_api_key_goes_to_the_browser_but_never_to_the_log_or_callback(
    forced: Settings, store: TokenStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keyed = replace(forced, env={**forced.env, "MEDIAGURU_API_KEY": "s3cr3t-key"})
    opened: list[str] = []
    monkeypatch.setattr("mediaguru.oauth.webbrowser.open", lambda url: opened.append(url) and False)  # "no browser"
    seen: list[str] = []
    caplog.set_level("INFO", logger="mediaguru.oauth")
    with pytest.raises(AuthError, match="timed out"):
        await run_server_auth(make_fake_mg(keyed, store), "x", open_browser=True, timeout=1, on_url=seen.append)
    assert opened
    assert opened[0].endswith("?key=s3cr3t-key")
    assert "s3cr3t-key" not in caplog.text
    assert all("s3cr3t-key" not in u for u in seen)
