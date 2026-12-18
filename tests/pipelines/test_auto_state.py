"""Tests for the auto-response state, cursor and user cache (no network)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from mediaguru.errors import ConfigError
from mediaguru.pipelines.auto_state import AutoState, CursorStore, UserCache, write_json_atomic
from mediaguru.platforms.x_read import XPost, XUser


def _post(post_id: str, conversation_id: str = "1") -> XPost:
    return XPost(
        id=post_id,
        text=f"text {post_id}",
        author_id="7",
        conversation_id=conversation_id,
        created_at=None,
        lang="en",
        parent_id=None,
        mentions=("me",),
        reply_count=None,
    )


def test_write_json_atomic_leaves_no_temp_file(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "file.json"
    write_json_atomic(target, {"a": "é"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": "é"}
    assert [p.name for p in target.parent.iterdir()] == ["file.json"]


def test_cursor_only_moves_forward(tmp_path: Path) -> None:
    cursor = CursorStore(tmp_path / "c.json")
    assert cursor.get() is None
    cursor.advance("10")
    cursor.advance("5")
    assert cursor.get() == "10"
    cursor.advance("9")  # compared as integers, not strings
    assert cursor.get() == "10"
    cursor.advance("100")
    assert CursorStore(tmp_path / "c.json").get() == "100"


def test_cursor_write_is_atomic(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    CursorStore(path).advance("42")
    assert [p.name for p in tmp_path.iterdir()] == ["c.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"since_id": "42"}


def test_cursor_unreadable_file_is_none_with_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "c.json"
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert CursorStore(path).get() is None
    assert "c.json" in caplog.text
    path.write_text('{"since_id": "abc"}', encoding="utf-8")
    assert CursorStore(path).get() is None
    path.write_text("[1]", encoding="utf-8")
    assert CursorStore(path).get() is None


def test_dry_stores_write_nothing(tmp_path: Path) -> None:
    cursor = CursorStore(tmp_path / "c.json", persist=False)
    cursor.advance("10")
    users = UserCache(tmp_path / "u.json", persist=False)
    users.put(XUser("1", "bob", 5))
    state = AutoState.open(tmp_path, persist=False)
    state.enqueue([_post("3")])
    state.save()
    assert list(tmp_path.iterdir()) == []


def test_user_cache_expires_after_30_days(tmp_path: Path) -> None:
    clock = [1000.0]
    cache = UserCache(tmp_path / "u.json", now=lambda: clock[0])
    assert cache.get("1") is None
    cache.put(XUser("1", "bob", 12))
    clock[0] += 30 * 86400 - 1
    assert cache.get("1") == XUser("1", "bob", 12)
    reloaded = UserCache(tmp_path / "u.json", now=lambda: clock[0])
    assert reloaded.get("1") == XUser("1", "bob", 12)
    clock[0] += 2
    assert cache.get("1") is None
    assert reloaded.get("1") is None


def test_user_cache_keeps_unknown_followers(tmp_path: Path) -> None:
    cache = UserCache(tmp_path / "u.json")
    cache.put(XUser("2", "amy", None))
    assert UserCache(tmp_path / "u.json").get("2") == XUser("2", "amy", None)


def test_user_cache_unreadable_file_is_empty_with_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "u.json"
    path.write_text("nope", encoding="utf-8")
    cache = UserCache(path)
    with caplog.at_level(logging.WARNING):
        assert cache.get("1") is None
    assert "u.json" in caplog.text
    cache.put(XUser("1", "bob", 1))
    assert UserCache(path).get("1") == XUser("1", "bob", 1)


def test_user_cache_skips_malformed_entries(tmp_path: Path) -> None:
    path = tmp_path / "u.json"
    path.write_text(json.dumps({"users": {"1": "oops", "2": {"username": "x"}}}), encoding="utf-8")
    cache = UserCache(path)
    assert cache.get("1") is None
    assert cache.get("2") is None


def test_enqueue_skips_known_ids(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.enqueue([_post("1"), _post("2")]) == 2
    state.mark("2", "replied", reply_id="99")
    assert state.enqueue([_post("1"), _post("2"), _post("3"), _post("3")]) == 1
    assert state.next_pending() is not None


def test_next_pending_is_oldest_first(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.next_pending() is None
    state.enqueue([_post("9"), _post("100"), _post("20")])
    first = state.next_pending()
    assert first is not None
    assert first.id == "9"  # integer order, not "100" < "20" < "9"
    state.mark("9", "skipped", reason="link")
    nxt = state.next_pending()
    assert nxt is not None
    assert nxt.id == "20"


def test_mark_records_status_and_leaves_the_queue(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("5")])
    assert state.status("5") is None
    state.mark("5", "sending")
    assert state.status("5") == "sending"
    assert state.next_pending() is None
    state.mark("5", "replied", reply_id="77")
    assert state.status("5") == "replied"
    state.save()
    done = json.loads((tmp_path / "auto_response" / "state.json").read_text(encoding="utf-8"))["done"]["5"]
    assert done["status"] == "replied"
    assert done["reply_id"] == "77"
    assert done["reason"] is None
    assert done["at"]


def test_state_round_trips_through_disk(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.me is None
    assert state.timeline_started is False
    state.set_me("42", "mediaguru")
    state.enqueue([_post("1"), _post("2", "1")])
    state.mark("1", "failed", reason="boom")
    state.bump_thread("1")
    state.reply_counts["8"] = 3
    state.timeline_started = True
    state.truncated_polls = 2
    state.search_attempts["8"] = 1
    state.prepare_attempts["2"] = 2
    state.remember(_post("8"))
    state.save()
    assert [p.name for p in (tmp_path / "auto_response").iterdir()] == ["state.json"]

    again = AutoState.open(tmp_path)
    assert again.me == {"id": "42", "username": "mediaguru"}
    nxt = again.next_pending()
    assert nxt == _post("2", "1")
    assert again.status("1") == "failed"
    assert again.replies_in("1") == 1
    assert again.reply_counts == {"8": 3}
    assert again.timeline_started is True
    assert again.truncated_polls == 2
    assert again.search_attempts == {"8": 1}
    assert again.prepare_attempts == {"2": 2}
    assert again.recall("8") == _post("8")


def test_a_state_file_without_the_retry_counters_loads_with_zeros(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / "state.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"queue": [], "done": {}, "threads": {}}), encoding="utf-8")
    state = AutoState.open(tmp_path)
    assert state.truncated_polls == 0
    assert state.search_attempts == {}
    assert state.prepare_attempts == {}


def test_next_pending_can_skip_comments(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("9"), _post("20")])
    nxt = state.next_pending({"9"})
    assert nxt is not None
    assert nxt.id == "20"
    assert state.next_pending({"9", "20"}) is None
    first = state.next_pending(())
    assert first is not None
    assert first.id == "9"


def test_bump_attempt_counts_and_a_final_status_forgets_it(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("9")])
    assert state.bump_attempt("9") == 1
    assert state.bump_attempt("9") == 2
    state.mark("9", "failed", reason="boom")
    assert state.prepare_attempts == {}


def test_missing_state_is_empty(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.me is None
    assert state.next_pending() is None
    assert state.reply_counts == {}
    assert state.recall("1") is None
    assert not (tmp_path / "auto_response").exists()


def test_sending_becomes_failed_unknown_on_recovery(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("1"), _post("2")])
    state.mark("1", "sending")
    state.mark("2", "replied", reply_id="9")
    assert state.recover_unknown() == ["1"]
    assert state.status("1") == "failed"
    assert state.status("2") == "replied"
    assert state.recover_unknown() == []
    state.save()
    done = json.loads((tmp_path / "auto_response" / "state.json").read_text(encoding="utf-8"))["done"]
    assert done["1"]["reason"] == "unknown outcome after a crash"


@pytest.mark.parametrize(
    "content",
    [
        "{broken",
        "[]",
        json.dumps({"queue": "x"}),
        json.dumps({"queue": [{"id": "1"}]}),
        json.dumps({"done": {"1": "x"}}),
        json.dumps({"me": {"id": 1}}),
        json.dumps({"threads": {"1": "many"}}),
        json.dumps({"truncated_polls": "2"}),
        json.dumps({"truncated_polls": True}),
        json.dumps({"truncated_polls": -1}),
        json.dumps({"search_attempts": {"1": "x"}}),
        json.dumps({"prepare_attempts": {"1": "x"}}),
    ],
)
def test_corrupt_state_raises_config_error_naming_the_file(tmp_path: Path, content: str) -> None:
    path = tmp_path / "auto_response" / "state.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=r"state\.json"):
        AutoState.open(tmp_path)


def test_unreadable_state_raises_config_error(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / "state.json"
    path.mkdir(parents=True)  # a folder where the file should be
    with pytest.raises(ConfigError, match=r"state\.json"):
        AutoState.open(tmp_path)


def test_thread_reply_counter(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.replies_in("1") == 0
    state.bump_thread("1")
    state.bump_thread("1")
    state.bump_thread("2")
    assert state.replies_in("1") == 2
    assert state.replies_in("2") == 1


def test_recall_returns_what_was_remembered(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    assert state.recall("5") is None
    state.remember(_post("5"))
    assert state.recall("5") == _post("5")
