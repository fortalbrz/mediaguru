"""Live tests against the real LinkedIn API (posts to the authorized member, then deletes them).

Prerequisites: ``LINKEDIN_CLIENT_ID``, ``LINKEDIN_CLIENT_SECRET`` and an authorized token (``mediaguru auth
linkedin``). Video tests also need ``MEDIAGURU_LIVE_VIDEO=<small .mp4>``. Cost: LinkedIn is free but every post is
real (and public unless stated); texts are unique and contain no URLs. Posts are deleted afterwards; a failed
deletion is reported loudly. Run: ``uv run pytest -m live --no-cov -s tests/live -k linkedin``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from mediaguru import MediaGuru
from mediaguru.markup import format_text
from mediaguru.models import Visibility
from tests.live.conftest import ALT_TEXT, Cleanup

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.live


def test_whoami(linkedin_mg: MediaGuru) -> None:
    """The stored token identifies the member."""
    info = linkedin_mg.status()["linkedin"]
    assert info["authorized"] is True, info["error"]
    assert info["error"] is None
    assert isinstance(info["account"], dict)
    assert info["account"].get("id")


def test_text_post_and_delete(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """A text post is published, has an id, and is deleted."""
    result = linkedin_mg.post(unique_text, to=["linkedin"])["linkedin"]
    cleanup.track(result)
    assert result.ok, result.error
    assert result.id
    assert cleanup.delete(result).ok


def test_image_post_with_alt(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str, png_path: Path) -> None:
    """An image with alt text is uploaded and posted."""
    result = linkedin_mg.post(unique_text, png_path, to=["linkedin"], alt=ALT_TEXT)["linkedin"]
    cleanup.track(result)
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_video_post(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str, video_path: Path) -> None:
    """A video is uploaded and posted."""
    result = linkedin_mg.post(unique_text, video_path, to=["linkedin"])["linkedin"]
    cleanup.track(result)
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_dry_run_validates_without_posting(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """Dry run succeeds and sends nothing."""
    result = linkedin_mg.post(unique_text, to=["linkedin"], dry_run=True)["linkedin"]
    cleanup.track(result)
    assert result.ok
    assert result.dry_run
    assert result.id is None


def test_markdown_round_trip(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """Markdown converted by ``format_text`` (with LinkedIn reserved characters) is accepted."""
    text = format_text(
        f"**{unique_text}**\n\n- *italic* item (parentheses) [brackets]\n- `code` #mediaguru", platform="linkedin"
    )
    result = linkedin_mg.post(text, to=["linkedin"])["linkedin"]
    cleanup.track(result)
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_connections_visibility(linkedin_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """A post visible to connections only is accepted."""
    result = linkedin_mg.post(unique_text, to=["linkedin"], visibility=Visibility.CONNECTIONS)["linkedin"]
    cleanup.track(result)
    assert result.ok, result.error
    assert cleanup.delete(result).ok
