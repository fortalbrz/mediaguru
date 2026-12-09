"""Tests for ``mediaguru.history``."""

from __future__ import annotations

from pathlib import Path

from mediaguru.history import PREVIEW, History
from mediaguru.models import PostResult


def test_record_and_recent_newest_first(tmp_path: Path) -> None:
    h = History(tmp_path)
    for i in range(3):
        h.record(PostResult("x", ok=True, id=str(i)), f"text {i}")
    ids = [e["id"] for e in h.recent()]
    assert ids == ["2", "1", "0"]
    assert [e["id"] for e in h.recent(limit=2)] == ["2", "1"]
    assert h.recent(limit=0) == []


def test_text_is_truncated_and_unicode_kept(tmp_path: Path) -> None:
    h = History(tmp_path / "sub" / "dir")
    h.record(PostResult("x", ok=True), "é" * 500)
    entry = h.recent()[0]
    assert entry["text"] == "é" * PREVIEW
    assert entry["ok"] is True


def test_recent_without_file_is_empty(tmp_path: Path) -> None:
    assert History(tmp_path).recent() == []


def test_corrupt_and_non_dict_lines_are_skipped(tmp_path: Path) -> None:
    h = History(tmp_path)
    h.record(PostResult("x", ok=True, id="a"), "t")
    with h.path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n[1, 2]\n")
    assert [e["id"] for e in h.recent()] == ["a"]


def test_write_failure_is_logged_not_raised(tmp_path: Path, caplog) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    History(blocker).record(PostResult("x", ok=True), "t")  # parent is a file -> OSError
    assert "could not write history" in caplog.text
