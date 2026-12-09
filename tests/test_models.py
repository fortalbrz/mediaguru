"""Tests for ``mediaguru.models``."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaguru.errors import ValidationError
from mediaguru.models import Media, Post, PostResult, Report, Visibility


def test_media_from_path_image_and_video(tmp_path: Path) -> None:
    img = tmp_path / "a.png"
    img.write_bytes(b"12345")
    vid = tmp_path / "b.mp4"
    vid.write_bytes(b"1")
    gif = tmp_path / "c.gif"
    gif.write_bytes(b"1")
    m = Media.from_path(str(img), "alt text")
    assert (m.mime, m.alt, m.size) == ("image/png", "alt text", 5)
    assert not m.is_video
    assert Media.from_path(vid).is_video
    assert Media.from_path(gif).is_gif


def test_media_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="not found"):
        Media.from_path(tmp_path / "nope.png")


def test_media_directory_is_not_a_file(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Media.from_path(tmp_path)


@pytest.mark.parametrize("name", ["a.txt", "noext"])
def test_media_unsupported_type(tmp_path: Path, name: str) -> None:
    f = tmp_path / name
    f.write_text("x")
    with pytest.raises(ValidationError, match="unsupported"):
        Media.from_path(f)


def test_post_defaults_and_visibility() -> None:
    p = Post("hi")
    assert p.media == ()
    assert p.visibility is Visibility.PUBLIC
    assert Visibility("CONNECTIONS") is Visibility.CONNECTIONS


def test_report_semantics_and_lookup() -> None:
    ok = PostResult("x", ok=True, id="1")
    bad = PostResult("linkedin", ok=False, error="boom")
    r = Report((ok, bad))
    assert not r.ok
    assert r.any_ok
    assert r["linkedin"] is bad
    with pytest.raises(KeyError):
        r["mastodon"]
    assert Report((ok,)).ok
    assert not Report().ok
    assert not Report().any_ok


def test_to_dict_is_json_friendly() -> None:
    r = Report((PostResult("x", ok=True, id="1", url="u", dry_run=True),))
    assert r.to_dict() == {
        "ok": True,
        "results": [{"platform": "x", "ok": True, "id": "1", "url": "u", "error": None, "dry_run": True}],
    }
