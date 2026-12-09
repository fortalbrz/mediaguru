"""Server tests: a fake platform and a MediaGuru wired to it (no network)."""
# ruff: file-ignore[non-empty-init-module]

from __future__ import annotations

import httpx

from mediaguru import MediaGuru, Post, PostResult, Settings
from mediaguru.errors import PlatformError
from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.tokens import Token, TokenStore

LIMIT = 50


class FakePlatform(Platform):
    """Records calls; limit of 50 characters."""

    def __init__(self, settings: Settings, name: str) -> None:
        super().__init__(settings)
        self.name = name
        self.title = name.upper()
        self.published: list[Post] = []
        self.deleted: list[str] = []
        self.fail_delete = False

    def validate(self, post: Post) -> list[str]:
        return [f"too long ({len(post.text)}>{LIMIT})"] if len(post.text) > LIMIT else []

    def authorize(self) -> AuthRequest:
        self.settings.credentials(self.name)
        return AuthRequest(url=f"https://auth.example/{self.name}?state=st-{self.name}", state=f"st-{self.name}")

    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:
        if code == "bad":
            raise PlatformError("code rejected", status=400)
        return Token(access_token="SECRET-ACCESS", refresh_token="SECRET-REFRESH", expires_at=9e12)

    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        return token

    async def publish(self, http: httpx.AsyncClient, token: Token, post: Post) -> PostResult:
        self.published.append(post)
        return PostResult(self.name, ok=True, id=f"{self.name}-1", url=f"https://example/{self.name}/1")

    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        if self.fail_delete:
            raise PlatformError("gone", status=404)
        self.deleted.append(post_id)

    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        return {"name": f"user-{self.name}"}


def make_fake_mg(settings: Settings, store: TokenStore) -> MediaGuru:
    """MediaGuru whose platforms are :class:`FakePlatform`."""
    mg = MediaGuru(settings, store=store)
    for name in ("x", "linkedin"):
        mg._platforms[name] = FakePlatform(settings, name)
    return mg
