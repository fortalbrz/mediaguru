"""``<PLATFORM>_AUTHORIZED_REDIRECT_URL``: the FastAPI/MCP apps serve exactly that path, guards follow it."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from mediaguru import Settings
from mediaguru.server import api, mcp, routes
from tests.server import make_fake_mg

if TYPE_CHECKING:
    from mediaguru.tokens import TokenStore

FORCED = "http://127.0.0.1:9100/oauth/x/callback"


@pytest.fixture
def forced(settings: Settings) -> Settings:
    return replace(settings, env={**settings.env, "X_AUTHORIZED_REDIRECT_URL": FORCED})


def client(settings: Settings, store: TokenStore) -> TestClient:
    return TestClient(
        api.create_app(make_fake_mg(settings, store)), base_url="http://127.0.0.1", follow_redirects=False
    )


def test_forced_path_serves_the_whole_flow(forced: Settings, store: TokenStore) -> None:
    c = client(forced, store)
    start = c.get("/oauth/x/callback")
    assert start.status_code == 302
    assert start.headers["location"].startswith("https://auth.example/x")
    done = c.get("/oauth/x/callback", params={"code": "c", "state": "st-x"})  # same browser: the cookie jar is kept
    assert done.status_code == 200
    token = store.get("x")
    assert token is not None
    assert token.access_token == "SECRET-ACCESS"


def test_default_path_still_works_next_to_the_forced_one(forced: Settings, store: TokenStore) -> None:
    assert client(forced, store).get("/linkedin/auth").status_code == 302
    assert client(forced, store).get("/x/auth").status_code == 302


def test_forced_callback_from_another_browser_is_refused(forced: Settings, store: TokenStore) -> None:
    c = client(forced, store)
    c.get("/oauth/x/callback")
    attacker = client(forced, store)
    assert attacker.get("/oauth/x/callback", params={"code": "c", "state": "st-x"}).status_code == 400


def test_api_key_guard_treats_the_forced_path_like_an_auth_path(forced: Settings, store: TokenStore) -> None:
    keyed = replace(forced, env={**forced.env, routes.API_KEY_ENV: "k3y"})
    c = client(keyed, store)
    assert c.get("/oauth/x/callback").status_code == 401  # flow start needs the key
    assert c.get("/oauth/x/callback", params={"key": "k3y"}).status_code == 302
    assert c.get("/oauth/x/callback", params={"code": "c", "state": "nope"}).status_code == 400  # callback is open
    assert c.get("/status").status_code == 401


def test_forced_host_is_allowed_and_foreign_hosts_are_not(settings: Settings) -> None:
    forced_host = replace(settings, env={**settings.env, "LINKEDIN_AUTHORIZED_REDIRECT_URL": "http://app.local:81/li"})
    assert "app.local" in routes.allowed_hosts(forced_host)
    assert "app.local" not in routes.allowed_hosts(settings)


def test_path_helpers(forced: Settings, settings: Settings) -> None:
    assert routes.auth_path_platforms(forced) == {"/oauth/x/callback": "x"}
    assert routes.auth_path_platforms(settings) == {}
    assert "/oauth/x/callback" in routes.auth_paths(forced)
    assert routes.auth_paths(forced) >= routes.AUTH_PATHS


def test_mcp_app_serves_the_forced_path(forced: Settings, store: TokenStore) -> None:
    app = mcp.create_mcp_app(make_fake_mg(forced, store), forced)
    paths = {getattr(r, "path", None) for r in app.routes}
    assert {"/oauth/x/callback", "/x/auth", "/linkedin/auth", "/health"} <= paths
