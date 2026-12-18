"""Tests for the auto-response state, cursor and user cache (no network)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from mediaguru.errors import ConfigError
from mediaguru.pipelines import auto_state
from mediaguru.pipelines.auto_state import (
    MIN_POST_ID,
    X_EPOCH_MS,
    AutoState,
    CursorStore,
    InstanceLock,
    UserCache,
    hold_instance_lock,
    lock_path_for,
    snowflake_at,
    write_json_atomic,
)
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


def test_a_failed_write_leaves_no_temp_file_and_keeps_the_old_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "file.json"
    write_json_atomic(target, {"old": 1})

    def refuse(_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(auto_state.os, "fsync", refuse)
    with pytest.raises(OSError, match="disk full"):
        write_json_atomic(target, {"new": 2})
    assert [p.name for p in tmp_path.iterdir()] == ["file.json"]
    assert json.loads(target.read_text(encoding="utf-8")) == {"old": 1}


def test_a_payload_that_cannot_be_encoded_leaves_no_temp_file(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        write_json_atomic(tmp_path / "file.json", {"bad": object()})
    assert list(tmp_path.iterdir()) == []


def test_the_data_is_flushed_to_disk_before_the_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    real_fsync, real_replace = auto_state.os.fsync, Path.replace

    def fsync(fd: int) -> None:
        order.append("fsync")
        real_fsync(fd)

    def replace(self: Path, target: Path) -> Path:
        order.append("replace")
        return real_replace(self, target)

    monkeypatch.setattr(auto_state.os, "fsync", fsync)
    monkeypatch.setattr(Path, "replace", replace)
    write_json_atomic(tmp_path / "file.json", {"a": 1})
    assert order == ["fsync", "replace"]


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


def test_recovery_counts_the_possibly_sent_reply_in_its_conversation(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("1", "9")])
    state.mark("1", "sending", conversation_id="9")
    state.save()
    reopened = AutoState.open(tmp_path)  # the process died here
    assert reopened.replies_in("9") == 0
    assert reopened.recover_unknown() == ["1"]
    assert reopened.status("1") == "failed"
    assert reopened.replies_in("9") == 1  # it may be public: it counts against max_depth
    assert reopened.recover_unknown() == []
    assert reopened.replies_in("9") == 1  # and only once


def test_recovery_of_a_sending_entry_without_a_conversation_still_fails_it(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.mark("1", "sending")  # written by an older version
    assert state.recover_unknown() == ["1"]
    assert state.replies_in("1") == 0


def test_a_comment_that_is_both_queued_and_done_is_not_queued_again(tmp_path: Path) -> None:
    state = AutoState.open(tmp_path)
    state.enqueue([_post("1"), _post("2")])
    state.save()
    path = tmp_path / "auto_response" / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["done"] = {"1": {"status": "replied", "reason": None, "reply_id": "9", "at": "x"}}  # a crash between steps
    path.write_text(json.dumps(data), encoding="utf-8")
    again = AutoState.open(tmp_path)
    assert again.status("1") == "replied"
    nxt = again.next_pending()
    assert nxt is not None
    assert nxt.id == "2"
    again.mark("2", "skipped", reason="x")
    assert again.next_pending() is None


def test_a_done_entry_without_a_status_counts_as_failed(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / "state.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"done": {"1": {"reason": "old"}, "2": {"status": None}}}), encoding="utf-8")
    state = AutoState.open(tmp_path)
    assert state.status("1") == "failed"
    assert state.status("2") == "failed"
    assert state.enqueue([_post("1")]) == 0


def test_the_lock_path_is_beside_the_state(tmp_path: Path) -> None:
    assert AutoState.open(tmp_path, persist=False).lock_path == tmp_path / "auto_response" / ".lock"
    assert lock_path_for(tmp_path) == AutoState.open(tmp_path).lock_path


def test_a_snowflake_for_a_time_decodes_back_to_it() -> None:
    seed = snowflake_at(1_800_000_000.0)
    assert (int(seed) >> 22) + X_EPOCH_MS == 1_800_000_000_000
    assert int(seed) >= MIN_POST_ID
    assert int(snowflake_at(1_288_834_974.657)) == 0  # the epoch itself decodes to id 0, which is no post


def test_a_second_lock_on_the_same_file_fails_until_the_first_is_released(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / ".lock"
    with InstanceLock(path):
        with pytest.raises(ConfigError, match=r"another auto_response is running on .*" + tmp_path.name):
            InstanceLock(path).acquire()
        assert path.exists()
    with InstanceLock(path):  # released: the file is only a rendezvous point
        pass


def test_a_lock_that_was_never_taken_releases_quietly(tmp_path: Path) -> None:
    InstanceLock(tmp_path / ".lock").release()


def test_the_lock_is_released_when_the_block_raises(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    with pytest.raises(RuntimeError), InstanceLock(path):
        raise RuntimeError("boom")
    with InstanceLock(path):
        pass


def test_hold_instance_lock_is_reentrant_in_one_process_and_still_excludes_others(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / ".lock"
    with hold_instance_lock(path):
        with hold_instance_lock(path), pytest.raises(ConfigError, match="another auto_response"):
            InstanceLock(path).acquire()  # run_cycle inside a CLI that already holds it
        with pytest.raises(ConfigError, match="another auto_response"):
            InstanceLock(path).acquire()  # the inner exit did not release the outer hold
    with InstanceLock(path):  # fully released
        pass
    with hold_instance_lock(path):
        pass


def test_hold_instance_lock_fails_when_another_holder_has_it(tmp_path: Path) -> None:
    path = tmp_path / "auto_response" / ".lock"
    with InstanceLock(path), pytest.raises(ConfigError, match="another auto_response"), hold_instance_lock(path):
        pytest.fail("must not get the lock")
    with hold_instance_lock(path):  # a failed attempt leaves nothing behind
        pass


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
