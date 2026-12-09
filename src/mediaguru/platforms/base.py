"""The contract every social platform implements.

A platform object is **stateless and pure**: all state (HTTP client, token, settings) is passed in, so one
instance is safe to share between concurrent tasks. Platforms *raise* ``PlatformError`` / ``AuthError`` /
``ValidationError``; ``mediaguru.client.MediaGuru`` is the only place that converts them to sentinels.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

from mediaguru.config import Settings
from mediaguru.models import Post, PostResult
from mediaguru.tokens import Token


@dataclass(frozen=True, slots=True)
class AuthRequest:
    """Start of an authorization-code flow.

    Attributes:
        url: Where to send the user's browser.
        state: Anti-CSRF value to be echoed back on the redirect.
        verifier: PKCE code verifier to keep until the code is exchanged (empty when unused).
    """

    url: str
    state: str
    verifier: str = ""


class Platform(ABC):
    """One social network."""

    #: Short machine name, also the URL segment (``/x/auth``) and the env/token key.
    name: str
    #: Human name for messages.
    title: str

    def __init__(self, settings: Settings) -> None:
        """Bind the platform to its settings.

        Args:
            settings: Loaded settings (scopes, API versions, redirect URI, environment).
        """
        self.settings = settings

    @abstractmethod
    def validate(self, post: Post) -> list[str]:
        """Check a post against this platform's limits without any network call.

        Args:
            post: Candidate post.

        Returns:
            Human readable problems; empty when the post is publishable.
        """

    @abstractmethod
    def authorize(self) -> AuthRequest:
        """Build the authorization URL (state, PKCE challenge, scopes, redirect URI).

        Returns:
            The request to redirect the user to.

        Raises:
            ConfigError: Client credentials are not in the environment.
        """

    @abstractmethod
    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:
        """Trade the authorization ``code`` for a token (and fetch platform identity such as the person URN).

        Args:
            http: Shared async client.
            code: Authorization code from the redirect.
            verifier: PKCE verifier returned by :meth:`authorize`.

        Returns:
            The new token.

        Raises:
            AuthError: The platform rejected the code.
        """

    @abstractmethod
    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        """Get a fresh access token.

        Args:
            http: Shared async client.
            token: Expired token holding a refresh token.

        Returns:
            The replacement token (refresh tokens may rotate: always persist the result).

        Raises:
            AuthError: Not refreshable or rejected; the user must run ``auth`` again.
        """

    @abstractmethod
    async def publish(self, http: httpx.AsyncClient, token: Token, post: Post) -> PostResult:
        """Upload media then create the post.

        Args:
            http: Shared async client.
            token: Valid token.
            post: Post to publish (already validated).

        Returns:
            A successful ``PostResult`` with ``id`` and ``url``.

        Raises:
            PlatformError: The API refused or failed.
        """

    @abstractmethod
    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        """Delete a post created by this account.

        Args:
            http: Shared async client.
            token: Valid token.
            post_id: Id returned by :meth:`publish`.

        Raises:
            PlatformError: The API refused or failed.
        """

    @abstractmethod
    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        """Identify the authorized account (used by ``status`` and by live tests as a cheap token check).

        Args:
            http: Shared async client.
            token: Valid token.

        Returns:
            At least ``{"id": ..., "name": ...}``.

        Raises:
            PlatformError: The API refused or failed.
        """
