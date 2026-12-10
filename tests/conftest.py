"""Shared fixtures: offline settings, a token store in tmp_path and a MediaGuru wired to a MockTransport."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.tokens import Token, TokenStore

ISOLATED_PREFIXES = (
    *("X_", "LINKEDIN_", "MEDIAGURU_"),
    *("LLMROUTER_", "CLAUDE_", "ANTHROPIC_", "GEMINI_", "GOOGLE_", "AGY_", "CODEX_", "OLLAMA_", "LLAMACPP_"),
    *("OPENAI_", "DIFFUSERS_", "AI_GATEWAY_"),
)
ENV = {
    "X_CLIENT_ID": "x-id",
    "X_CLIENT_SECRET": "x-secret",
    "LINKEDIN_CLIENT_ID": "li-id",
    "LINKEDIN_CLIENT_SECRET": "li-secret",
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings with fake credentials and a throw-away data dir (``max_retries=0`` keeps tests fast)."""
    return Settings(data_dir=tmp_path, max_retries=0, env=dict(ENV))


@pytest.fixture
def store(settings: Settings) -> TokenStore:
    """Empty token store (env is the fake one, so no real ``*_ACCESS_TOKEN`` can leak in)."""
    return TokenStore(settings.data_dir, settings.env)


@pytest.fixture
def authorized(store: TokenStore) -> TokenStore:
    """Store holding a valid token for both platforms."""
    store.put("x", Token(access_token="x-access", refresh_token="x-refresh", expires_at=9e12))
    store.put("linkedin", Token(access_token="li-access", expires_at=9e12, extra={"person_urn": "urn:li:person:abc"}))
    return store


@pytest.fixture
def make_mg(
    settings: Settings, authorized: TokenStore
) -> Callable[[Callable[[httpx.Request], httpx.Response]], MediaGuru]:
    """Factory: ``make_mg(handler)`` returns a MediaGuru whose HTTP traffic goes to ``handler`` only."""

    def _make(handler: Callable[[httpx.Request], httpx.Response]) -> MediaGuru:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return MediaGuru(settings, store=authorized, http=client)

    return _make


@pytest.fixture(autouse=True)
def _isolated_environment(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline tests never see the developer's ``./.env`` or credentials: run in an empty dir, clean env.

    Live tests (marker ``live``) are the exception: they need the real environment.
    """
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("mediaguru.config.DEFAULT_DATA_DIR", str(tmp_path / "default-home"))  # not ~/.mediaguru
    # whatever ./.env loaded; pyllmrouter also loads ./.env into os.environ when it is first imported
    for name in [n for n in os.environ if n.startswith(ISOLATED_PREFIXES)]:
        monkeypatch.delenv(name)
