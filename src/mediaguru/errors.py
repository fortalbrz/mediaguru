"""Exception hierarchy.

Two tiers (AGENTS.md section 3): configuration and authorization problems detected *before* work starts
raise one of these. Everything that goes wrong *while publishing* is caught at the platform boundary and
returned as ``PostResult(ok=False, error=...)``; ``PlatformError`` is the internal carrier for that.
"""  # noqa: E501

from __future__ import annotations


class MediaGuruError(Exception):
    """Base class of every error raised by this package."""


class ConfigError(MediaGuruError):
    """Missing or invalid configuration (for example an unset ``X_CLIENT_ID``)."""


class AuthError(MediaGuruError):
    """No usable token for a platform, or the OAuth handshake failed."""


class ValidationError(MediaGuruError):
    """A post cannot be published as written (too long, unsupported media, missing file)."""


class PlatformError(MediaGuruError):
    """A remote API call failed. Caught inside ``MediaGuru`` and turned into a failed ``PostResult``."""  # noqa: E501

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False) -> None:
        """Create the error.

        Args:
            message: Human readable, secret-free description.
            status: HTTP status when the failure came from a response.
            retryable: True for transient failures (429, 5xx, network).
        """
        super().__init__(message)
        self.status = status
        self.retryable = retryable
