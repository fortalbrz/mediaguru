"""Loopback OAuth: real 127.0.0.1 socket on an ephemeral port, fake platform, no external network."""

from __future__ import annotations

import asyncio
import dataclasses
import socket
from typing import Any

import httpx
import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.errors import AuthError, ConfigError
from mediaguru.oauth import new_state, pkce_pair, run_local_auth
from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.tokens import Token, TokenStore


class FakePlatform(Platform):
    """Only the OAuth half is real; everything else is unused."""

    name = "x"
    title = "X"

    def __init__(self, settings: Settings, *, reject: bool = False) -> None:
        super().__init__(settings)
        self.reject = reject
        self.codes: list[str] = []

    def validate(self, post: Any) -> list[str]:
        return []

    def authorize(self) -> AuthRequest:
        self.settings.credentials(self.name)
        return AuthRequest(url="https://example.test/authorize", state=new_state(), verifier="ver")

    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:
        self.codes.append(code)
        if self.reject:
            raise AuthError("code rejected")
        return Token(access_token="tok-" + code, expires_at=9e12)

    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        return token

    async def publish(self, http: httpx.AsyncClient, token: Token, post: Any) -> Any:
        raise NotImplementedError

    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        raise NotImplementedError

    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        return {}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def port() -> int:
    return _free_port()


@pytest.fixture
def mg(settings: Settings, store: TokenStore, port: int) -> MediaGuru:
    s = dataclasses.replace(settings, public_url=f"http://127.0.0.1:{port}", port=port)
    client = MediaGuru(s, store=store)
    client._platforms["x"] = FakePlatform(s)
    return client


class Flow:
    """Starts ``run_local_auth`` and exposes the URL it announced."""

    def __init__(self, mg: MediaGuru, **kw: Any) -> None:
        self.mg = mg
        self.urls: list[str] = []
        self.task = asyncio.create_task(run_local_auth(mg, "x", open_browser=False, on_url=self.urls.append, **kw))

    async def ready(self) -> str:
        while not self.urls:
            await asyncio.sleep(0.01)
            if self.task.done():
                self.task.result()
        return self.urls[0]

    def state(self) -> str:
        return next(iter(self.mg._pending))


async def _get(port: int, path: str) -> httpx.Response:
    async with httpx.AsyncClient() as c:
        return await c.get(f"http://127.0.0.1:{port}{path}")


async def test_happy_path_stores_token(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    assert await flow.ready() == "https://example.test/authorize"
    resp = await _get(port, f"/x/auth?code=abc&state={flow.state()}")
    token = await flow.task
    assert resp.status_code == 200
    assert "close this window" in resp.text
    assert token.access_token == "tok-abc"
    assert mg.store.get("x") == token


async def test_denied_by_user(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    resp = await _get(port, f"/x/auth?error=access_denied&state={flow.state()}")
    assert resp.status_code == 400
    with pytest.raises(AuthError, match="access_denied"):
        await flow.task


async def test_error_without_matching_state_does_not_end_flow(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    assert (await _get(port, "/x/auth?error=access_denied")).status_code == 400
    assert (await _get(port, "/x/auth?error=access_denied&state=forged")).status_code == 400
    await asyncio.sleep(0.2)
    assert not flow.task.done()
    await _get(port, f"/x/auth?code=ok&state={flow.state()}")
    assert (await flow.task).access_token == "tok-ok"


async def test_state_mismatch_does_not_end_flow(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    resp = await _get(port, "/x/auth?code=abc&state=forged")
    assert resp.status_code == 400
    await asyncio.sleep(0.2)
    assert not flow.task.done()
    assert mg.store.get("x") is None
    await _get(port, f"/x/auth?code=ok&state={flow.state()}")
    await flow.task


async def test_port_cannot_be_shared(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            s.bind(("127.0.0.1", port))
    await _get(port, f"/x/auth?code=ok&state={flow.state()}")
    await flow.task


async def test_ignores_other_paths_and_incomplete_queries(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    assert (await _get(port, "/favicon.ico")).status_code == 404
    assert (await _get(port, "/x/auth")).status_code == 400
    assert (await _get(port, "/x/auth?code=abc")).status_code == 400
    assert not flow.task.done()
    await _get(port, f"/x/auth?code=ok&state={flow.state()}")
    assert (await flow.task).access_token == "tok-ok"


async def test_non_get_is_rejected(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    async with httpx.AsyncClient() as c:
        resp = await c.post(f"http://127.0.0.1:{port}/x/auth?code=a&state={flow.state()}")
    assert resp.status_code == 501
    assert not flow.task.done()
    await _get(port, f"/x/auth?code=ok&state={flow.state()}")
    await flow.task


async def test_error_text_is_escaped_and_truncated(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    await _get(port, "/x/auth?error=" + "x" * 500 + f"&state={flow.state()}")
    with pytest.raises(AuthError) as info:
        await flow.task
    assert len(str(info.value)) < 200


async def test_exchange_rejected_maps_to_auth_error(mg: MediaGuru, port: int) -> None:
    mg._platforms["x"] = FakePlatform(mg.settings, reject=True)
    flow = Flow(mg)
    await flow.ready()
    await _get(port, f"/x/auth?code=abc&state={flow.state()}")
    with pytest.raises(AuthError, match="rejected"):
        await flow.task


async def test_timeout(mg: MediaGuru) -> None:
    flow = Flow(mg, timeout=0.2)
    with pytest.raises(AuthError, match="timed out"):
        await flow.task


async def test_server_is_shut_down_afterwards(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg, timeout=0.2)
    with pytest.raises(AuthError):
        await flow.task
    with socket.socket() as s:  # port is free again
        s.bind(("127.0.0.1", port))


async def test_cancel_still_releases_port(mg: MediaGuru, port: int) -> None:
    flow = Flow(mg)
    await flow.ready()
    flow.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flow.task
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


async def test_missing_credentials_is_config_error(settings: Settings, store: TokenStore) -> None:
    s = dataclasses.replace(settings, env={})
    client = MediaGuru(s, store=store)
    client._platforms["x"] = FakePlatform(s)
    with pytest.raises(ConfigError):
        await run_local_auth(client, "x", open_browser=False)


async def test_port_in_use_is_config_error(mg: MediaGuru, port: int) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", port))
        busy.listen()
        with pytest.raises(ConfigError, match="cannot listen"):
            await run_local_auth(mg, "x", open_browser=False)


async def test_https_redirect_is_config_error(mg: MediaGuru) -> None:
    mg.settings = dataclasses.replace(mg.settings, public_url="https://example.test")
    mg._platforms["x"] = FakePlatform(mg.settings)
    with pytest.raises(ConfigError, match="http redirect"):
        await run_local_auth(mg, "x", open_browser=False)


async def test_bad_port_is_config_error(mg: MediaGuru) -> None:
    mg.settings = dataclasses.replace(mg.settings, public_url="http://127.0.0.1:99999")
    mg._platforms["x"] = FakePlatform(mg.settings)
    with pytest.raises(ConfigError):
        await run_local_auth(mg, "x", open_browser=False)


@pytest.mark.parametrize("opened", [True, False])
async def test_browser_opened_via_webbrowser(
    mg: MediaGuru, port: int, monkeypatch: pytest.MonkeyPatch, opened: bool
) -> None:
    seen: list[str] = []
    loop = asyncio.get_running_loop()
    called = asyncio.Event()

    def fake_open(url: str) -> bool:
        seen.append(url)
        loop.call_soon_threadsafe(called.set)
        return opened

    monkeypatch.setattr("mediaguru.oauth.webbrowser.open", fake_open)
    task = asyncio.create_task(run_local_auth(mg, "x", timeout=5))
    await asyncio.wait_for(called.wait(), 5)
    assert seen == ["https://example.test/authorize"]
    await _get(port, f"/x/auth?code=abc&state={next(iter(mg._pending))}")
    assert (await task).access_token == "tok-abc"


async def test_code_never_logged(mg: MediaGuru, port: int, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    flow = Flow(mg)
    await flow.ready()
    await _get(port, f"/x/auth?code=SECRETCODE&state={flow.state()}")
    token = await flow.task
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("mediaguru"))
    assert "SECRETCODE" not in ours
    assert token.access_token not in ours


def test_pkce_and_state() -> None:
    v, c = pkce_pair()
    assert len(v) >= 43
    assert c
    assert "=" not in c
    assert new_state() != new_state()
