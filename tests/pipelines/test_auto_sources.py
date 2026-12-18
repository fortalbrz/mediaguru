"""Tests for the auto-response comment sources (offline: httpx.MockTransport through ``make_mg``)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from mediaguru.client import MediaGuru
from mediaguru.errors import ValidationError
from mediaguru.pipelines.auto_sources import (
    CommentSource,
    Fetched,
    MentionsSource,
    TimelineSource,
    eligible,
    make_source,
)
from mediaguru.pipelines.auto_state import AutoState, CursorStore
from mediaguru.platforms.x_read import XPost

ME = "42"


def _raw(post_id: int, text: str = "@me hi", reply_count: int | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": str(post_id),
        "text": text,
        "author_id": "7",
        "conversation_id": str(post_id),
        "entities": {"mentions": [{"username": "Me"}]},
    }
    if reply_count is not None:
        raw["public_metrics"] = {"reply_count": reply_count}
    return raw


def _post(text: str = "@me hi", author_id: str = "7", mentions: tuple[str, ...] = ("me",)) -> XPost:
    return XPost(
        id="9",
        text=text,
        author_id=author_id,
        conversation_id="1",
        created_at=None,
        lang=None,
        parent_id=None,
        mentions=mentions,
        reply_count=None,
    )


class Server:
    """Answers the X read endpoints from canned pages and records every request."""

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(200, json=self.pages[min(len(self.seen), len(self.pages)) - 1])

    def query(self, index: int) -> dict[str, list[str]]:
        return parse_qs(self.seen[index].url.query.decode())


@pytest.fixture
def state(tmp_path: Path) -> AutoState:
    return AutoState(tmp_path / "state.json")


@pytest.fixture
def cursor(tmp_path: Path) -> CursorStore:
    return CursorStore(tmp_path / "cursor.json")


# -- mentions ---------------------------------------------------------------------------------------------------


async def test_mentions_first_run_sets_cursor_and_returns_nothing(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    server = Server([{"data": [_raw(30), _raw(20)], "meta": {"newest_id": "30"}}])
    fetched = await MentionsSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert fetched == Fetched(posts=(), newest_id="30")
    assert len(server.seen) == 1
    assert server.query(0)["max_results"] == ["5"]
    assert "since_id" not in server.query(0)
    assert cursor.get() is None  # the source never writes the cursor
    assert state.reply_counts == {}


async def test_mentions_bootstrap_without_meta_newest_id_uses_the_max_post_id(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    server = Server([{"data": [_raw(20), _raw(30), _raw(25)]}])  # a response with data and no meta.newest_id
    fetched = await MentionsSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert fetched == Fetched(posts=(), newest_id="30")


async def test_mentions_poll_without_meta_newest_id_uses_the_max_post_id(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore, tmp_path: Path
) -> None:
    CursorStore(tmp_path / "cursor.json").advance("1")
    server = Server([{"data": [_raw(20), _raw(30)], "meta": {"next_token": "t"}}, {"data": [_raw(25)]}])
    fetched = await MentionsSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(fetched.posts) == 3
    assert fetched.newest_id == "30"


async def test_mentions_preview_without_cursor_returns_the_newest_five(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    data = [_raw(i) for i in range(35, 30, -1)]
    server = Server([{"data": data, "meta": {"newest_id": "35"}}])
    fetched = await MentionsSource(preview=True).fetch(make_mg(server), state, cursor, me_id=ME)
    assert [p.id for p in fetched.posts] == ["35", "34", "33", "32", "31"]
    assert len(server.seen) == 1
    assert server.query(0)["max_results"] == ["5"]
    assert cursor.get() is None


async def test_mentions_follow_next_token_and_report_newest_id(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore, tmp_path: Path
) -> None:
    CursorStore(tmp_path / "cursor.json").advance("100")
    first = {
        "data": [_raw(i) for i in range(300, 200, -1)],
        "meta": {"newest_id": "300", "next_token": "tok2"},
    }
    second = {"data": [_raw(i) for i in range(200, 150, -1)], "meta": {"newest_id": "200"}}
    server = Server([first, second])
    fetched = await MentionsSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(fetched.posts) == 150
    assert fetched.newest_id == "300"
    assert len(server.seen) == 2
    assert server.query(0)["since_id"] == ["100"]
    assert server.query(1)["since_id"] == ["100"]
    assert "pagination_token" not in server.query(0)
    assert server.query(1)["pagination_token"] == ["tok2"]
    assert server.query(0)["max_results"] == ["100"]


async def test_mentions_stop_at_max_pages(
    make_mg: Callable[..., MediaGuru],
    state: AutoState,
    cursor: CursorStore,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    CursorStore(tmp_path / "cursor.json").advance("1")
    page = {"data": [_raw(50)], "meta": {"newest_id": "50", "next_token": "more"}}
    server = Server([page])
    with caplog.at_level(logging.WARNING, logger="mediaguru.pipelines.auto_sources"):
        fetched = await MentionsSource(max_pages=2).fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(server.seen) == 2
    assert len(fetched.posts) == 2
    assert fetched.newest_id is None  # older mentions were never read: the cursor must not move
    assert fetched.truncated is True  # the cycle counts these polls and gives up after three
    assert "cursor was not advanced" in caplog.text


async def test_mentions_exhausted_listing_at_the_page_cap_still_returns_the_max_id(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore, tmp_path: Path
) -> None:
    CursorStore(tmp_path / "cursor.json").advance("1")
    first = {"data": [_raw(60)], "meta": {"newest_id": "60", "next_token": "more"}}
    last = {"data": [_raw(50)], "meta": {"newest_id": "50"}}
    server = Server([first, last])
    fetched = await MentionsSource(max_pages=2).fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(server.seen) == 2
    assert [p.id for p in fetched.posts] == ["60", "50"]
    assert fetched.newest_id == "60"
    assert fetched.truncated is False


def test_mentions_default_page_cap_is_twenty() -> None:
    assert MentionsSource()._max_pages == 20  # noqa: SLF001


async def test_mentions_empty_poll_returns_no_newest_id(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore, tmp_path: Path
) -> None:
    CursorStore(tmp_path / "cursor.json").advance("100")
    server = Server([{"meta": {"result_count": 0}}])
    fetched = await MentionsSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert fetched == Fetched()
    assert cursor.get() == "100"


# -- timeline ---------------------------------------------------------------------------------------------------


async def test_timeline_first_run_records_counts_only(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    page = {"data": [_raw(3, "a", 2), _raw(2, "b", 0), _raw(1, "c")], "meta": {"newest_id": "3"}}
    server = Server([page])
    fetched = await TimelineSource(50).fetch(make_mg(server), state, cursor, me_id=ME)
    assert fetched.posts == ()
    assert fetched.reply_counts == {"3": 2, "2": 0, "1": 0}
    assert len(server.seen) == 1  # no search
    assert server.seen[0].url.path == f"/2/users/{ME}/tweets"
    assert server.query(0)["max_results"] == ["50"]
    assert state.reply_counts == {}  # the source never writes the state
    assert not state.timeline_started


async def test_timeline_searches_only_posts_whose_reply_count_grew(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    state.timeline_started = True
    state.reply_counts = {"3": 1, "2": 4, "1": 0}
    timeline = {"data": [_raw(3, "a", 1), _raw(2, "b", 6), _raw(1, "c", 0)], "meta": {"newest_id": "3"}}
    comments = [{**_raw(i, "@me nice"), "conversation_id": "2"} for i in (99, 98)]
    search = {"data": comments, "meta": {"newest_id": "99"}}
    server = Server([timeline, search])
    fetched = await TimelineSource(3).fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(server.seen) == 2
    assert server.seen[1].url.path == "/2/tweets/search/recent"
    assert server.query(1)["query"] == ["conversation_id:2"]
    assert [p.id for p in fetched.posts] == ["99", "98"]
    assert fetched.reply_counts == {"3": 1, "2": 6, "1": 0}
    assert state.reply_counts == {"3": 1, "2": 4, "1": 0}


async def test_timeline_new_post_counts_from_zero(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    state.timeline_started = True
    server = Server([{"data": [_raw(5, "new", 1)]}, {"data": [_raw(6)]}])
    fetched = await TimelineSource().fetch(make_mg(server), state, cursor, me_id=ME)
    assert query_conversation(server) == ["conversation_id:5"]
    assert [p.id for p in fetched.posts] == ["6"]


async def _timeline_with_search(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore, replies: int
) -> Fetched:
    """Post 2 grew from 4 to 6; the search returns ``replies`` posts."""
    state.timeline_started = True
    state.reply_counts = {"2": 4}
    comments = [{**_raw(100 + i, "@me nice"), "conversation_id": "2"} for i in range(replies)]
    server = Server([{"data": [_raw(2, "b", 6)]}, {"data": comments}])
    return await TimelineSource().fetch(make_mg(server), state, cursor, me_id=ME)


async def test_timeline_reports_a_post_as_incomplete_when_the_search_returns_fewer_replies_than_the_growth(
    make_mg: Callable[..., MediaGuru],
    state: AutoState,
    cursor: CursorStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="mediaguru.pipelines.auto_sources"):
        fetched = await _timeline_with_search(make_mg, state, cursor, 1)
    assert len(fetched.posts) == 1
    assert fetched.incomplete == ("2",)
    assert fetched.reply_counts == {"2": 6}  # the true count: the cycle decides whether to keep the old one
    assert "search for 2 found 1 post(s)" in caplog.text


async def test_timeline_reports_a_post_as_incomplete_when_the_search_page_is_full(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    fetched = await _timeline_with_search(make_mg, state, cursor, 100)
    assert len(fetched.posts) == 100
    assert fetched.incomplete == ("2",)
    assert fetched.reply_counts == {"2": 6}


async def test_timeline_has_no_incomplete_post_after_a_normal_search(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    fetched = await _timeline_with_search(make_mg, state, cursor, 99)
    assert fetched.reply_counts == {"2": 6}
    assert fetched.incomplete == ()


def query_conversation(server: Server) -> list[str]:
    return [q for i in range(1, len(server.seen)) for q in server.query(i)["query"]]


async def test_timeline_preview_searches_the_newest_posts_with_replies(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    data = [_raw(i, "p", 0 if i % 2 else 1) for i in range(20, 0, -1)]  # even ids have replies
    pages: list[dict[str, Any]] = [{"data": data}]
    pages += [{"data": [_raw(1000 + i)]} for i in range(10)]
    server = Server(pages)
    fetched = await TimelineSource(50, preview=True).fetch(make_mg(server), state, cursor, me_id=ME)
    assert query_conversation(server) == [f"conversation_id:{i}" for i in (20, 18, 16, 14, 12)]
    assert len(fetched.posts) == 5
    assert not state.timeline_started


async def test_timeline_preview_after_first_snapshot_behaves_normally(
    make_mg: Callable[..., MediaGuru], state: AutoState, cursor: CursorStore
) -> None:
    state.timeline_started = True
    state.reply_counts = {"2": 1}
    server = Server([{"data": [_raw(2, "p", 1)]}])
    fetched = await TimelineSource(preview=True).fetch(make_mg(server), state, cursor, me_id=ME)
    assert len(server.seen) == 1
    assert fetched.posts == ()


# -- eligible ---------------------------------------------------------------------------------------------------


def test_eligible_skips_own_comment() -> None:
    assert eligible(_post(author_id=ME), me_id=ME, my_username="me") == "own comment"


def test_eligible_requires_our_mention_case_insensitive() -> None:
    assert eligible(_post(mentions=("someone",)), me_id=ME, my_username="me") == "does not mention us"
    assert eligible(_post(mentions=()), me_id=ME, my_username="me") == "does not mention us"
    assert eligible(_post(mentions=("me",)), me_id=ME, my_username="ME") is None
    assert eligible(_post(mentions=("me",)), me_id=ME, my_username="Me") is None


def test_eligible_skips_text_that_is_only_mentions() -> None:
    assert eligible(_post(text="@me  @friend \n"), me_id=ME, my_username="me") == "empty"
    assert eligible(_post(text="   "), me_id=ME, my_username="me") == "empty"
    assert eligible(_post(text="@me thanks!"), me_id=ME, my_username="me") is None


# -- make_source ------------------------------------------------------------------------------------------------


def test_make_source_builds_the_named_source() -> None:
    mentions: CommentSource = make_source("mentions", 50)
    timeline: CommentSource = make_source("timeline", 20, preview=True)
    assert isinstance(mentions, MentionsSource)
    assert isinstance(timeline, TimelineSource)


def test_make_source_rejects_unknown_name() -> None:
    with pytest.raises(ValidationError, match="source"):
        make_source("feed", 50)
