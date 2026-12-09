"""Live tests against the real X API (posts to the authorized account, then deletes them).

Prerequisites: ``X_CLIENT_ID``, ``X_CLIENT_SECRET`` and an authorized token (``mediaguru auth x``). Video tests also
need ``MEDIAGURU_LIVE_VIDEO=<small .mp4>``. Cost: X bills per post (roughly 6 posts per full run, all deleted);
texts are unique and contain no URLs. A 402 "credits depleted" result counts as a pass (with a warning):
only billing is missing.
Run: ``make live-x``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from mediaguru import MediaGuru
from mediaguru.errors import ValidationError
from mediaguru.markup import format_text
from mediaguru.tokens import Token
from tests.live.conftest import ALT_TEXT, Cleanup, no_credits

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.live


def test_whoami(x_mg: MediaGuru) -> None:
    """The stored token identifies an account."""
    info = x_mg.status()["x"]
    assert info["authorized"] is True, info["error"]
    assert info["error"] is None
    assert isinstance(info["account"], dict)
    assert info["account"].get("id")


def test_token_refresh(x_mg: MediaGuru) -> None:
    """An expired access token is refreshed with the real refresh token and persisted.

    The original token is only written back when the refresh did not happen: X refresh tokens are single use, so
    restoring a consumed one would break the authorization.
    """
    original = x_mg.store.get("x")
    if original is None or not original.refresh_token:
        pytest.skip("no X refresh token stored (authorize with the offline.access scope)")
    if x_mg.settings.env.get("X_ACCESS_TOKEN") and not x_mg.settings.env.get("X_REFRESH_TOKEN"):
        pytest.skip("X_ACCESS_TOKEN without X_REFRESH_TOKEN: the token is not refreshable")
    expired = Token(
        access_token=original.access_token,
        refresh_token=original.refresh_token,
        expires_at=1.0,
        scope=original.scope,
        extra=dict(original.extra),
    )
    x_mg.store.put("x", expired)
    try:
        info = x_mg.status()["x"]
        assert info["error"] is None, info["error"]
        current = x_mg.store.get("x")
        assert current is not None
        assert not current.expired(), "token was not refreshed"
        assert current.access_token != original.access_token
    finally:
        current = x_mg.store.get("x")
        if current is None or current.expired():
            x_mg.store.put("x", original)  # refresh failed: leave the store as it was


def test_text_post_and_delete(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """A text post is published, has an id, and is deleted."""
    result = x_mg.post(unique_text, to=["x"])["x"]
    cleanup.track(result)
    if no_credits(result):
        return
    assert result.ok, result.error
    assert result.id
    assert cleanup.delete(result).ok


def test_image_post_with_alt(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str, png_path: Path) -> None:
    """An image with alt text is uploaded and posted."""
    result = x_mg.post(unique_text, png_path, to=["x"], alt=ALT_TEXT)["x"]
    cleanup.track(result)
    if no_credits(result):
        return
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_video_post(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str, video_path: Path) -> None:
    """A video goes through the chunked upload and is posted."""
    result = x_mg.post(unique_text, video_path, to=["x"])["x"]
    cleanup.track(result)
    if no_credits(result):
        return
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_dry_run_validates_without_posting(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """Dry run succeeds, sends nothing, and an over-long text is rejected before any request."""
    result = x_mg.post(unique_text, to=["x"], dry_run=True)["x"]
    cleanup.track(result)
    assert result.ok
    assert result.dry_run
    assert result.id is None
    with pytest.raises(ValidationError):
        x_mg.post(unique_text + " word" * 80, to=["x"], dry_run=True)


def test_markdown_round_trip(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """Markdown converted by ``format_text`` is accepted by X."""
    text = format_text(f"**{unique_text}**\n\n- *italic* item\n- `code` item #mediaguru", platform="x")
    result = x_mg.post(text, to=["x"])["x"]
    cleanup.track(result)
    if no_credits(result):
        return
    assert result.ok, result.error
    assert cleanup.delete(result).ok


def test_thread_of_two(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """A long text becomes a reply chain of two posts, all deleted afterwards."""
    text = unique_text + " alpha beta gamma delta" * 16
    reports = x_mg.thread(text, to=["x"])
    cleanup.track(*reports)
    if no_credits(*reports):
        return
    assert len(reports) == 2
    assert all(r["x"].ok for r in reports), [r["x"].error for r in reports]
    for report in reversed(reports):
        assert cleanup.delete(report["x"]).ok


def test_duplicate_post_is_a_sentinel(x_mg: MediaGuru, cleanup: Cleanup, unique_text: str) -> None:
    """An identical second post comes back as ``ok=False`` instead of raising."""
    first = x_mg.post(unique_text, to=["x"])["x"]
    cleanup.track(first)
    if no_credits(first):
        return
    assert first.ok, first.error
    second = x_mg.post(unique_text, to=["x"])["x"]
    cleanup.track(second)  # tracked in case X accepted it: nothing may stay public
    assert not second.ok, "X accepted an identical second post; the duplicate mapping needs a new look"
    assert second.error
    assert cleanup.delete(first).ok
