"""Plain, immutable value objects shared by every layer (SDK, CLI, API, MCP)."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from mediaguru.errors import ValidationError

IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
VIDEO_TYPES = frozenset({"video/mp4", "video/quicktime"})


class Visibility(StrEnum):
    """Who can see the post."""

    PUBLIC = "PUBLIC"
    CONNECTIONS = "CONNECTIONS"  # LinkedIn only; X posts are always public.


@dataclass(frozen=True, slots=True)
class Media:
    """One image, GIF or video attached to a post.

    Attributes:
        path: Local file.
        mime: MIME type, guessed from the file name when built with :meth:`from_path`.
        alt: Accessibility description (strongly recommended for images).
    """

    path: Path
    mime: str
    alt: str | None = None

    @classmethod
    def from_path(cls, path: str | Path, alt: str | None = None) -> Media:
        """Build a ``Media`` from a file name, checking it exists and has a supported type.

        Args:
            path: File on disk.
            alt: Optional alt text.

        Returns:
            The media object.

        Raises:
            ValidationError: Missing file or unsupported type.
        """
        p = Path(path).expanduser()
        if not p.is_file():
            raise ValidationError(f"media file not found: {p}")  # noqa: TRY003
        mime = mimetypes.guess_type(p.name)[0] or ""
        if mime not in IMAGE_TYPES | VIDEO_TYPES:
            raise ValidationError(f"unsupported media type {mime or 'unknown'!r} for {p.name}")  # noqa: TRY003
        return cls(path=p, mime=mime, alt=alt)

    @property
    def is_video(self) -> bool:
        """True for video files."""
        return self.mime in VIDEO_TYPES

    @property
    def is_gif(self) -> bool:
        """True for animated GIFs."""
        return self.mime == "image/gif"

    @property
    def size(self) -> int:
        """File size in bytes."""
        return self.path.stat().st_size


@dataclass(frozen=True, slots=True)
class Post:
    """What to publish.

    Attributes:
        text: Post body, already in the final plain form (see ``mediaguru.markup`` to convert Markdown).
        media: Attachments. Platform limits are enforced by each platform's ``validate``.
        visibility: Audience (LinkedIn honours it, X ignores it).
        reply_to: Id of a post to reply to (X thread / comment). Platform specific id.
    """

    text: str
    media: tuple[Media, ...] = ()
    visibility: Visibility = Visibility.PUBLIC
    reply_to: str | None = None


@dataclass(frozen=True, slots=True)
class PostResult:
    """Outcome of one platform call. Never raises: ``ok`` tells the story.

    Attributes:
        platform: ``"x"`` or ``"linkedin"``.
        ok: True when the platform accepted the post (or the dry run validated it).
        id: Platform post id (tweet id / ``urn:li:share:...``).
        url: Public permalink when known.
        error: Secret-free failure description when ``ok`` is False.
        dry_run: True when nothing was sent.
    """

    platform: str
    ok: bool
    id: str | None = None
    url: str | None = None
    error: str | None = None
    dry_run: bool = False

    def to_dict(self) -> dict[str, object]:
        """JSON friendly view (used by CLI ``--json``, API and MCP)."""
        return {
            "platform": self.platform,
            "ok": self.ok,
            "id": self.id,
            "url": self.url,
            "error": self.error,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True, slots=True)
class Report:
    """Results of one publish call, one entry per requested platform."""

    results: tuple[PostResult, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        """True when every platform succeeded."""
        return bool(self.results) and all(r.ok for r in self.results)

    @property
    def any_ok(self) -> bool:
        """True when at least one platform succeeded."""
        return any(r.ok for r in self.results)

    def __getitem__(self, platform: str) -> PostResult:
        """Look a result up by platform name.

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            The matching result.

        Raises:
            KeyError: The platform was not part of the call.
        """
        for r in self.results:
            if r.platform == platform:
                return r
        raise KeyError(platform)

    def to_dict(self) -> dict[str, object]:
        """JSON friendly view."""
        return {"ok": self.ok, "results": [r.to_dict() for r in self.results]}
