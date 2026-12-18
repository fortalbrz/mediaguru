"""Offline tests of the X read layer (parsers and ``XPlatform`` read methods, httpx.MockTransport only)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from mediaguru.config import Settings
from mediaguru.errors import PlatformError
from mediaguru.platforms.x import XPlatform
from mediaguru.platforms.x_read import POST_FIELDS, XPost, XUser, parse_page, parse_posts, parse_user
from mediaguru.tokens import Token

TOKEN = Token(access_token="tok", refresh_token="ref")

REPLY = {
    "id": "10",
    "text": "@Me nice post",
    "author_id": "7",
    "conversation_id": "5",
    "created_at": "2026-12-17T10:00:00.000Z",
    "lang": "en",
    "entities": {"mentions": [{"username": "Me"}]},
    "referenced_tweets": [{"type": "replied_to", "id": "9"}],
    "public_metrics": {"reply_count": 2},
}


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    """Async client answering from ``handler``."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def recorder(payload: dict[str, Any], status: int = 200) -> tuple[list[httpx.Request], httpx.AsyncClient]:
    """A client that answers ``payload`` and records every request."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=payload)

    return seen, client(handler)


def query(request: httpx.Request) -> dict[str, list[str]]:
    """Decoded query string of ``request``."""
    return parse_qs(request.url.query.decode())


@pytest.fixture
def px(settings: Settings) -> XPlatform:
    """The platform under test."""
    return XPlatform(settings)


# -- parsers ---------------------------------------------------------------------------------------------------


def test_parse_page_maps_fields() -> None:
    page = parse_page({"data": [REPLY], "meta": {"newest_id": "10", "next_token": "abc", "result_count": 1}})
    (post,) = page.posts
    assert post.parent_id == "9"
    assert post.mentions == ("me",)
    assert post.reply_count == 2
    assert (post.id, post.author_id, post.conversation_id, post.lang) == ("10", "7", "5", "en")
    assert page.newest_id == "10"
    assert page.next_token == "abc"


def test_empty_result_is_an_empty_page() -> None:
    page = parse_page({"meta": {"result_count": 0}})
    assert page.posts == ()
    assert page.newest_id is None
    assert page.next_token is None


def test_sparse_post_gets_safe_defaults() -> None:
    (post,) = parse_posts({"data": [{"id": "3"}, {"text": "no id"}, "junk"]})
    assert post == XPost("3", "", "", "3", None, None, None, (), None)


@pytest.mark.parametrize(
    "broken",
    [
        {"entities": "oops"},
        {"entities": ["x"]},
        {"entities": {"mentions": "oops"}},
        {"entities": {"mentions": [None, "me", 3, {"username": 5}, {"username": None}]}},
        {"referenced_tweets": "oops"},
        {"referenced_tweets": [None, "x", 3, {"type": "replied_to"}, {"type": "replied_to", "id": None}]},
        {"public_metrics": "oops"},
        {"public_metrics": [1]},
        {"public_metrics": {"reply_count": "many"}},
    ],
)
def test_a_malformed_part_of_one_post_is_treated_as_missing(broken: dict[str, Any]) -> None:
    posts = parse_posts({"data": [{"id": "3", "text": "hi", "author_id": "7"} | broken, REPLY]})
    assert [p.id for p in posts] == ["3", "10"]  # the next post still parses
    assert posts[0] == XPost("3", "hi", "7", "3", None, None, None, (), None)
    assert posts[1].parent_id == "9"


def test_malformed_items_next_to_good_ones_are_skipped_one_by_one() -> None:
    raw = {
        "id": "3",
        "entities": {"mentions": ["x", {"username": "Bob"}]},
        "referenced_tweets": ["x", {"type": "quoted", "id": "1"}, {"type": "replied_to", "id": 9}],
    }
    (post,) = parse_posts({"data": [raw]})
    assert post.mentions == ("bob",)
    assert post.parent_id == "9"


@pytest.mark.parametrize("meta", ["oops", ["x"], 5])
def test_a_malformed_meta_is_an_empty_one(meta: Any) -> None:
    page = parse_page({"data": [REPLY], "meta": meta})
    assert [p.id for p in page.posts] == ["10"]
    assert page.newest_id is None
    assert page.next_token is None


def test_a_malformed_user_metrics_object_gives_unknown_followers() -> None:
    assert parse_user({"data": {"id": "7", "username": "bob", "public_metrics": "oops"}}).followers is None


def test_post_round_trips_through_json() -> None:
    (post,) = parse_posts({"data": [REPLY]})
    assert XPost.from_dict(json.loads(json.dumps(post.to_dict()))) == post


def test_parse_user_reads_followers() -> None:
    user = parse_user({"data": {"id": "7", "username": "bob", "public_metrics": {"followers_count": 12}}})
    assert user == XUser("7", "bob", 12)
    assert parse_user({"data": {"id": "7", "username": "bob"}}).followers is None


@pytest.mark.parametrize("payload", [{}, {"data": []}, {"data": {}}])
def test_parse_user_rejects_a_response_without_a_user(payload: dict[str, Any]) -> None:
    with pytest.raises(PlatformError):
        parse_user(payload)


# -- requests --------------------------------------------------------------------------------------------------


async def test_mentions_request_shape(px: XPlatform) -> None:
    seen, http = recorder({"data": [REPLY], "meta": {"newest_id": "10"}})
    page = await px.mentions(http, TOKEN, "42", since_id="5", pagination_token="pg")
    (req,) = seen
    assert req.method == "GET"
    assert req.url.path == "/2/users/42/mentions"
    q = query(req)
    assert q["since_id"] == ["5"]
    assert q["max_results"] == ["100"]
    assert q["pagination_token"] == ["pg"]
    assert q["tweet.fields"] == [POST_FIELDS]
    assert "expansions" not in q
    assert req.headers["Authorization"] == "Bearer tok"
    assert page.newest_id == "10"


async def test_mentions_without_cursor_omits_optional_params(px: XPlatform) -> None:
    seen, http = recorder({"meta": {"result_count": 0}})
    page = await px.mentions(http, TOKEN, "42")
    assert page.posts == ()
    assert "since_id" not in query(seen[0])
    assert "pagination_token" not in query(seen[0])


async def test_max_results_is_clamped(px: XPlatform) -> None:
    seen, http = recorder({})
    await px.mentions(http, TOKEN, "42", max_results=1)
    await px.search_conversation(http, TOKEN, "5", max_results=1)
    await px.user_posts(http, TOKEN, "42", max_results=500)
    await px.search_conversation(http, TOKEN, "5", max_results=500)
    assert [query(r)["max_results"] for r in seen] == [["5"], ["10"], ["100"], ["100"]]


async def test_user_posts_excludes_retweets_and_replies(px: XPlatform) -> None:
    seen, http = recorder({"data": [REPLY]})
    page = await px.user_posts(http, TOKEN, "42")
    assert seen[0].url.path == "/2/users/42/tweets"
    q = query(seen[0])
    assert q["exclude"] == ["retweets,replies"]
    assert q["max_results"] == ["50"]
    assert q["tweet.fields"] == [POST_FIELDS]
    assert "expansions" not in q
    assert len(page.posts) == 1


async def test_search_query_is_conversation_id(px: XPlatform) -> None:
    seen, http = recorder({"data": [REPLY]})
    await px.search_conversation(http, TOKEN, "5")
    assert seen[0].url.path == "/2/tweets/search/recent"
    q = query(seen[0])
    assert q["query"] == ["conversation_id:5"]
    assert q["tweet.fields"] == [POST_FIELDS]
    assert "expansions" not in q


async def test_get_posts_batches_ids_and_skips_empty(px: XPlatform) -> None:
    seen, http = recorder({"data": [REPLY]})
    assert await px.get_posts(http, TOKEN, []) == ()
    assert seen == []
    posts = await px.get_posts(http, TOKEN, ["1", "2"])
    assert seen[0].url.path == "/2/tweets"
    q = query(seen[0])
    assert q["ids"] == ["1,2"]
    assert q["tweet.fields"] == [POST_FIELDS]
    assert "expansions" not in q
    assert [p.id for p in posts] == ["10"]


async def test_get_posts_rejects_more_than_100_ids(px: XPlatform) -> None:
    seen, http = recorder({})
    with pytest.raises(ValueError, match="100"):
        await px.get_posts(http, TOKEN, [str(i) for i in range(101)])
    assert seen == []


async def test_user_by_id_reads_followers(px: XPlatform) -> None:
    seen, http = recorder({"data": {"id": "7", "username": "bob", "public_metrics": {"followers_count": 12}}})
    user = await px.user_by_id(http, TOKEN, "7")
    assert user == XUser("7", "bob", 12)
    assert seen[0].url.path == "/2/users/7"
    assert query(seen[0])["user.fields"] == ["public_metrics"]


async def test_bad_id_is_rejected_before_any_request(px: XPlatform) -> None:
    seen, http = recorder({})
    calls = [
        px.mentions(http, TOKEN, "4/2"),
        px.mentions(http, TOKEN, "42", since_id="x"),
        px.user_posts(http, TOKEN, "me"),
        px.search_conversation(http, TOKEN, "5 OR 6"),
        px.get_posts(http, TOKEN, ["1", "z"]),
        px.user_by_id(http, TOKEN, ""),
    ]
    for call in calls:
        with pytest.raises(PlatformError, match="invalid"):
            await call
    assert seen == []


async def test_http_error_becomes_platform_error(px: XPlatform) -> None:
    _, http = recorder({"title": "Too Many Requests"}, status=429)
    with pytest.raises(PlatformError) as err:
        await px.mentions(http, TOKEN, "42")
    assert err.value.status == 429


async def test_402_gets_the_friendly_message(px: XPlatform) -> None:
    _, http = recorder({}, status=402)
    with pytest.raises(PlatformError, match="credits"):
        await px.user_posts(http, TOKEN, "42")


@pytest.mark.parametrize("body", [b"<html>", b"[1]"])
async def test_a_non_object_body_is_a_platform_error(px: XPlatform, body: bytes) -> None:
    http = client(lambda _r: httpx.Response(200, content=body))
    with pytest.raises(PlatformError, match="X returned"):
        await px.user_by_id(http, TOKEN, "7")
