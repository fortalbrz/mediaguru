"""Tests for the on-disk store of scheduled posts."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mediaguru.drafting import Draft
from mediaguru.errors import ValidationError
from mediaguru.scheduled_posts import ScheduledStore

WHEN = datetime(2026, 12, 11, 8, 0)  # noqa: DTZ001
DRAFTS = (
    Draft("linkedin", "pt-BR", "Olá 🚀 mundo ção", 15, 3000, ()),
    Draft("x", "en", "one\n---\ntwo", 11, 280, ("too long",), ("one", "two")),
)


def test_add_then_pending_round_trips_every_draft(tmp_path: Path) -> None:
    ScheduledStore(tmp_path).add(WHEN, "Subject ✓", DRAFTS)
    [post] = ScheduledStore(tmp_path).pending()
    assert post.drafts == DRAFTS
    assert post.subject == "Subject ✓"
    assert post.when == WHEN
    assert not post.has_image


def test_add_copies_the_image(tmp_path: Path) -> None:
    src = tmp_path / "src.png"
    src.write_bytes(b"png")
    post = ScheduledStore(tmp_path / "data").add(WHEN, "s", DRAFTS, image=src, alt="an alt")
    src.unlink()
    assert post.image is not None
    assert post.image.exists()
    assert post.has_image
    [again] = ScheduledStore(tmp_path / "data").pending()
    assert again.alt == "an alt"
    assert again.image == post.image


def test_pending_is_chronological(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    for hour in (9, 7, 8):
        store.add(WHEN.replace(hour=hour), str(hour), DRAFTS)
    assert [p.when.hour for p in store.pending()] == [7, 8, 9]


def test_due_includes_equal_and_earlier_only(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    now = WHEN
    for delta in (-timedelta(days=1), timedelta(0), timedelta(seconds=1)):
        store.add(now + delta, "s", DRAFTS)
    assert [p.when for p in store.due(now)] == [now - timedelta(days=1), now]


def test_claim_succeeds_once(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post) is True
    assert store.claim(post) is False
    assert store.pending() == []


def test_finish_writes_done_and_removes_running(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(WHEN, "s", DRAFTS)
    assert store.claim(post)
    store.finish(post, ok=True, results=[{"platform": "x", "url": "u"}])
    folder = tmp_path / "scheduled"
    assert not (folder / f"{post.id}.running").exists()
    done = json.loads((folder / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is True
    assert done["results"] == [{"platform": "x", "url": "u"}]


def test_corrupt_file_is_skipped_with_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = ScheduledStore(tmp_path)
    good = store.add(WHEN, "s", DRAFTS)
    (tmp_path / "scheduled" / "bad.json").write_text("{garbage", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert [p.id for p in store.pending()] == [good.id]
    assert "skipping unreadable scheduled post" in caplog.text


def test_empty_drafts_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ScheduledStore(tmp_path).add(WHEN, "s", [])
