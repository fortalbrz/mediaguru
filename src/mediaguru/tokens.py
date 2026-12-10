"""Token persistence.

OAuth *client* secrets live in environment variables only. User *tokens* are obtained at runtime and
rotate (X refresh tokens are single use), so they must be persisted: one JSON file in ``data_dir``
(outside the repository). Tokens are never logged or returned by the API/MCP servers.

Environment seed (CI / containers): ``<X|LINKEDIN>_ACCESS_TOKEN`` and/or
``<X|LINKEDIN>_REFRESH_TOKEN`` (plus optional ``LINKEDIN_PERSON_URN``).
Without a refresh token the access token is used as is (not refreshable).
With a refresh token the access token (X: valid 2 hours) is renewed automatically,
also when it is missing, and because X refresh tokens are single use the rotated
tokens are saved to ``tokens.json``, tagged with a fingerprint of the env refresh
token they descend from: while the env value is unchanged the file wins, when you
put a new value in the environment it wins again.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from mediaguru.errors import AuthError

logger = logging.getLogger(__name__)

SEED_KEY = "env_seed"  # extra key: fingerprint of the env refresh token a stored token descends from
EXPIRY_SKEW = 60  # seconds: refresh slightly before the real expiry


@dataclass(frozen=True, slots=True)
class Token:
    """An OAuth 2.0 user token.

    Attributes:
        access_token: Bearer token (secret).
        refresh_token: Refresh token when the platform issued one (secret).
        expires_at: Unix time the access token expires; ``None`` when unknown.
        scope: Space separated granted scopes.
        extra: Platform data kept with the token, e.g. ``{"person_urn": "urn:li:person:..."}``.
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: float | None = None
    scope: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    def expired(self, now: float | None = None) -> bool:
        """True when the access token is expired (or about to be).

        Args:
            now: Clock override for tests.

        Returns:
            Whether a refresh is needed.
        """
        if self.expires_at is None:
            return False
        return (time.time() if now is None else now) >= self.expires_at - EXPIRY_SKEW

    @classmethod
    def from_response(cls, data: Mapping[str, object], *,
            extra: dict[str, str] | None = None) -> Token:
        """Build a token from an OAuth token-endpoint JSON body.

        Args:
            data: Parsed JSON (``access_token``, ``expires_in``, ``refresh_token``, ``scope``).
            extra: Platform data to keep.

        Returns:
            The token with ``expires_at`` computed from ``expires_in``.
        """
        expires_in = data.get("expires_in")
        if not data.get("access_token"):
            raise AuthError("token response has no access_token")  # noqa: TRY003
        return cls(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]) if data.get("refresh_token") else None,
            expires_at=time.time() + float(expires_in) if expires_in else None,  # type: ignore[arg-type]
            scope=str(data.get("scope", "")),
            extra=dict(extra or {}),
        )


def _replace(src: Path, dst: Path, attempts: int = 5) -> None:
    """``Path.replace`` that tolerates Windows' transient ``PermissionError`` (a reader holds the file open)."""
    for i in range(attempts):
        try:
            src.replace(dst)
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))
        else:
            return


class TokenStore:
    """JSON file of tokens keyed by platform, with environment overrides."""

    def __init__(self, directory: Path, env: Mapping[str, str] | None = None) -> None:
        """Create the store.

        Args:
            directory: Data directory; ``tokens.json`` is created inside on first save.
            env: Environment for the override variables (default ``os.environ``).
        """
        self.path = directory / "tokens.json"
        self._env = os.environ if env is None else env
        # one process, many threads; cross-process writers are not coordinated
        self._lock = threading.Lock()

    def get(self, platform: str) -> Token | None:
        """Return the token for ``platform`` or None (env override first, then file).

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            The token, or None when not authorized yet or the file is unreadable.
        """
        prefix = {"x": "X", "linkedin": "LINKEDIN"}.get(platform, platform.upper())
        access = self._env.get(f"{prefix}_ACCESS_TOKEN", "")
        refresh = self._env.get(f"{prefix}_REFRESH_TOKEN", "")
        stored = self.stored(platform)
        if not (access or refresh):
            return stored
        seed = _fingerprint(refresh) if refresh else ""
        if seed and stored is not None and stored.extra.get(SEED_KEY) == seed:
            return stored  # rotated descendant of the env refresh token: newer than the env values
        extra = {"person_urn": urn} if (urn := self._env.get(f"{prefix}_PERSON_URN")) else {}
        if seed:
            extra[SEED_KEY] = seed
        return Token(
            access_token=access,
            refresh_token=refresh or None,
            expires_at=None if access else 0.0,  # no access token yet: force a refresh on first use
            extra=extra,
        )

    def stored(self, platform: str) -> Token | None:
        """The token saved in the file (ignoring the environment), or None."""
        data = self._read().get(platform)
        if not data:
            return None
        try:
            return Token(**data)
        except (TypeError, ValueError):
            logger.warning("ignoring malformed token entry for %s", platform)
            return None

    def put(self, platform: str, token: Token) -> None:
        """Save a token atomically and restrict permissions where the OS supports it.

        Args:
            platform: ``"x"`` or ``"linkedin"``.
            token: Token to save.
        """
        prefix = {"x": "X", "linkedin": "LINKEDIN"}.get(platform, platform.upper())
        if refresh := self._env.get(f"{prefix}_REFRESH_TOKEN", ""):
            token = replace(token, extra={**token.extra, SEED_KEY: _fingerprint(refresh)})
        with self._lock:
            data = self._read()
            data[platform] = asdict(token)
            self._write(data)

    def delete(self, platform: str) -> bool:
        """Forget the stored token of ``platform``.

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            True when something was removed.
        """
        with self._lock:
            data = self._read()
            if platform not in data:
                return False
            del data[platform]
            self._write(data)
        return True

    def _write(self, data: dict[str, dict]) -> None:
        """Write the whole file atomically (unique temp file in the same directory, then replace).

        On POSIX the file is ``0600``. On Windows ``chmod`` only toggles the read-only bit, so the file relies
        on the ACL inherited from the per-user profile directory; keep ``data_dir`` there.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp is 0600
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".tokens-", suffix=".tmp")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            _replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    def _read(self) -> dict[str, dict]:
        """Read the whole file; a missing or corrupt file is an empty store."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.warning("token file %s is unreadable; treating as empty", self.path)
            return {}
        if not isinstance(data, dict):
            logger.warning("token file %s has an unexpected shape; treating as empty", self.path)
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict)}


def _fingerprint(refresh_token: str) -> str:
    """Short non-reversible tag of an env refresh token.

    (so the secret itself is never written twice).
    """
    return hashlib.sha256(refresh_token.encode()).hexdigest()[:16]
