"""Tests for the auto-response cycle and loop (offline: ``httpx.MockTransport`` through ``make_mg``, a fake chat)."""

from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from mediaguru import drafting
from mediaguru.client import MediaGuru
from mediaguru.config import Settings
from mediaguru.errors import AuthError, ConfigError, PlatformError
from mediaguru.pipelines.auto_response import Options, Outcome, preflight, run_cycle, run_forever
from mediaguru.pipelines.auto_sources import CommentSource, MentionsSource, TimelineSource
from mediaguru.pipelines.auto_state import MIN_POST_ID, X_EPOCH_MS, AutoState, CursorStore, InstanceLock, UserCache
from mediaguru.platforms.x_read import XPost
from mediaguru.tokens import TokenStore

ME = "42"
REPLY = "Fair point, and thanks for reading."
PROFILE = re.compile(r"^/2/users/\d+$")


def _raw(
    post_id: int | str,
    text: str = "@me what about costs?",
    *,
    author: str = "7",
    parent: str | None = "1",
    conversation: str = "1",
    mention: bool = True,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": str(post_id),
        "text": text,
        "author_id": author,
        "conversation_id": conversation,
        "entities": {"mentions": [{"username": "Me"}] if mention else []},
    }
    if parent:
        raw["referenced_tweets"] = [{"type": "replied_to", "id": parent}]
    return raw


class World:
    """A fake X: answers the endpoints the cycle uses from plain attributes and records the requests."""

    def __init__(self) -> None:
        self.mentions: list[dict[str, Any]] = []
        self.mention_pages: list[dict[str, Any]] | None = None
        self.ignore_since = False
        self.tweets: dict[str, dict[str, Any]] = {"1": _raw(1, "Backtests overfit", author=ME, parent=None)}
        self.timeline: list[dict[str, Any]] = []
        self.search: dict[str, list[dict[str, Any]]] = {}
        self.followers: dict[str, int] = {}
        self.post_statuses: list[int] = []
        self.post_body: bytes | None = None  # a raw error body (not JSON), for hostile text
        self.me_failures = 0
        self.lookup_failures = 0
        self.lookup_status = 503
        self.requests: list[httpx.Request] = []
        self.sent: list[dict[str, Any]] = []

    def paths(self, pattern: re.Pattern[str] | str) -> list[httpx.Request]:
        match = re.compile(pattern) if isinstance(pattern, str) else pattern
        return [r for r in self.requests if match.match(r.url.path)]

    def __call__(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
        self.requests.append(request)
        path = request.url.path
        query = parse_qs(request.url.query.decode())
        if path == "/2/users/me":
            if self.me_failures:
                self.me_failures -= 1
                return httpx.Response(500, json={"title": "down"})
            return httpx.Response(200, json={"data": {"id": ME, "name": "Me", "username": "me"}})
        if path == f"/2/users/{ME}/mentions":
            return httpx.Response(200, json=self._mentions(query))
        if path == f"/2/users/{ME}/tweets":
            return httpx.Response(200, json={"data": self.timeline})
        if path == "/2/tweets/search/recent":
            conversation = query["query"][0].split(":")[1]
            return httpx.Response(200, json={"data": self.search.get(conversation, [])})
        if PROFILE.match(path):
            user_id = path.rsplit("/", 1)[1]
            metrics = {"followers_count": self.followers.get(user_id, 0)}
            return httpx.Response(200, json={"data": {"id": user_id, "username": "u", "public_metrics": metrics}})
        if path == "/2/tweets" and request.method == "POST":
            self.sent.append(json.loads(request.content))
            status = self.post_statuses.pop(0) if self.post_statuses else 201
            if status >= 400:  # noqa: PLR2004
                if self.post_body is not None:
                    return httpx.Response(status, content=self.post_body)
                return httpx.Response(status, json={"title": "Forbidden", "detail": "not allowed"})
            return httpx.Response(status, json={"data": {"id": str(9000 + len(self.sent))}})
        if path == "/2/tweets":
            if self.lookup_failures:
                self.lookup_failures -= 1
                return httpx.Response(self.lookup_status, json={"title": "unavailable"})
            ids = query["ids"][0].split(",")
            return httpx.Response(200, json={"data": [self.tweets[i] for i in ids if i in self.tweets]})
        return httpx.Response(404, json={})

    def _mentions(self, query: dict[str, list[str]]) -> dict[str, Any]:
        if self.mention_pages is not None:
            index = min(len(self.paths(rf"/2/users/{ME}/mentions")), len(self.mention_pages)) - 1
            return self.mention_pages[index]
        since = int(query.get("since_id", ["0"])[0])
        found = [m for m in self.mentions if self.ignore_since or int(m["id"]) > since]
        found.sort(key=lambda m: int(m["id"]), reverse=True)
        if not found:
            return {"meta": {"result_count": 0}}
        return {"data": found, "meta": {"newest_id": found[0]["id"]}}


class Chats:
    """A fake chat factory: replays ``script`` (an exception in it is raised), then answers ``REPLY``."""

    def __init__(self, *script: str | Exception) -> None:
        self.script = list(script)
        self.calls = 0

    def __call__(self, settings: Settings) -> Chats:  # noqa: ARG002
        return self

    def set_system_message(self, text: str, /) -> None:
        pass

    async def achat(self, prompt: str, /) -> str:  # noqa: ARG002
        self.calls += 1
        item = self.script.pop(0) if self.script else REPLY
        if isinstance(item, Exception):
            raise item
        return item


class Sleeps:
    """A fake ``sleep`` that records the waits."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


class Env:
    """What one test needs: the world, the client, the persisted objects and the fakes."""

    def __init__(self, data_dir: Path, mg: MediaGuru, world: World) -> None:
        self.data_dir = data_dir
        self.mg = mg
        self.world = world
        self.state = AutoState.open(data_dir)
        self.cursor_path = data_dir / "x_mentions_cursor.json"
        self.cursor = CursorStore(self.cursor_path)
        self.users = UserCache(data_dir / "x_users.json")
        self.chats = Chats()
        self.sleeps = Sleeps()
        self.rng = random.Random(1)  # noqa: S311  (a fixed seed for the jitter, not security related)

    def options(self, source: CommentSource | None = None, **overrides: Any) -> Options:
        values: dict[str, Any] = {
            "source": source or MentionsSource(),
            "max_depth": 10,
            "gap": 60.0,
            "jitter": 30.0,
            "interval": 600.0,
            "min_followers": 0,
            "dry": False,
        }
        values.update(overrides)
        return Options(**values)

    async def cycle(self, options: Options | None = None, **kwargs: Any) -> list[Outcome]:
        return await run_cycle(
            self.mg,
            self.state,
            self.cursor,
            self.users,
            options or self.options(),
            chat_factory=self.chats,
            sleep=self.sleeps,
            rng=self.rng,
            **kwargs,
        )

    def reload(self) -> AutoState:
        return AutoState.open(self.data_dir)


@pytest.fixture
def env(settings: Settings, make_mg: Callable[..., MediaGuru]) -> Env:
    world = World()
    return Env(settings.data_dir, make_mg(world), world)


@pytest.fixture
def started(env: Env) -> Env:
    """An environment whose mentions cursor already exists (so mentions are answered, not bootstrapped)."""
    env.cursor.advance("50")
    return env


def _xpost(post_id: str, conversation: str = "1", author: str = "7") -> XPost:
    return XPost(post_id, "@me hi", author, conversation, None, None, "1", ("me",), None)


# -- the first start --------------------------------------------------------------------------------------------


async def test_first_run_answers_nothing_and_sets_the_cursor(env: Env) -> None:
    env.world.mentions = [_raw(30), _raw(20)]
    assert await env.cycle() == []
    assert env.cursor.get() == "30"
    assert env.world.sent == []
    assert env.chats.calls == 0
    assert env.sleeps.waits == []


async def test_empty_bootstrap_seeds_the_cursor_with_a_snowflake_an_hour_before_now(env: Env) -> None:
    now = 1_800_000_000.0
    assert await env.cycle(now=lambda: now) == []
    seed = env.cursor.get()
    # X rejects a since_id that is not a real post id; the hour of margin covers a local clock ahead of X's, and
    # loses nothing: the poll that seeds found no mention at all
    assert seed == str((int((now - 3600) * 1000) - X_EPOCH_MS) << 22)
    assert int(seed) >= 1 << 22
    env.world.mentions = [_raw(int(seed) + 1)]  # the first mention after the start is newer than the seed
    outcomes = await env.cycle(now=lambda: now)
    assert [(o.comment.id, o.status) for o in outcomes] == [(str(int(seed) + 1), "replied")]
    asked = [r for r in env.world.paths(rf"/2/users/{ME}/mentions") if "since_id" in r.url.params]
    assert asked[0].url.params["since_id"] == seed


async def test_a_clock_before_the_x_epoch_still_seeds_a_real_post_id(env: Env) -> None:
    assert await env.cycle(now=lambda: 0.0) == []
    assert env.cursor.get() == str(MIN_POST_ID)


async def test_a_dry_or_timeline_empty_bootstrap_does_not_seed_the_cursor(env: Env) -> None:
    await env.cycle(env.options(dry=True))
    assert not env.cursor_path.exists()
    await env.cycle(env.options(TimelineSource()))
    assert not env.cursor_path.exists()


async def test_timeline_first_run_records_the_counts_and_answers_nothing(env: Env) -> None:
    env.world.timeline = [
        _raw(2, "post", author=ME, parent=None, conversation="2") | {"public_metrics": {"reply_count": 3}}
    ]
    assert await env.cycle(env.options(TimelineSource())) == []
    assert env.state.reply_counts == {"2": 3}
    assert env.state.timeline_started is True
    assert env.reload().reply_counts == {"2": 3}
    assert not env.cursor_path.exists()


async def test_a_timeline_poll_answers_the_replies_of_a_post_whose_count_grew(env: Env) -> None:
    env.state.timeline_started = True
    env.state.reply_counts = {"2": 0}
    env.world.tweets["2"] = _raw(2, "post", author=ME, parent=None, conversation="2")
    env.world.timeline = [env.world.tweets["2"] | {"public_metrics": {"reply_count": 1}}]
    env.world.search = {"2": [_raw(70, parent="2", conversation="2")]}
    outcomes = await env.cycle(env.options(TimelineSource()))
    assert [(o.comment.id, o.status) for o in outcomes] == [("70", "replied")]
    assert env.state.reply_counts == {"2": 1}
    assert env.reload().reply_counts == {"2": 1}


# -- answering --------------------------------------------------------------------------------------------------


async def test_answers_one_comment_per_step_and_waits_between(started: Env) -> None:
    started.world.mentions = [_raw(103), _raw(101), _raw(102)]
    seen: list[Outcome] = []
    outcomes = await started.cycle(on_outcome=seen.append)
    assert [(o.comment.id, o.status, o.reply, o.reason) for o in outcomes] == [
        ("101", "replied", REPLY, None),
        ("102", "replied", REPLY, None),
        ("103", "replied", REPLY, None),
    ]
    assert [o.reply_id for o in outcomes] == ["9001", "9002", "9003"]
    assert seen == outcomes
    assert len(started.sleeps.waits) == 2
    assert all(60 <= w <= 90 for w in started.sleeps.waits)  # noqa: PLR2004
    assert [b["reply"]["in_reply_to_tweet_id"] for b in started.world.sent] == ["101", "102", "103"]
    assert started.cursor.get() == "103"
    again = started.reload()
    assert [again.status(i) for i in ("101", "102", "103")] == ["replied"] * 3
    assert again.replies_in("1") == 3


async def test_no_wait_when_the_queue_is_empty_after_the_last_reply(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    outcomes = await started.cycle()
    assert [o.status for o in outcomes] == ["replied"]
    assert started.sleeps.waits == []


async def test_reply_is_posted_as_a_reply_to_the_comment(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    await started.cycle()
    assert started.world.sent == [{"text": REPLY, "reply": {"in_reply_to_tweet_id": "101"}}]


async def test_answered_comment_is_not_answered_again_next_cycle(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    started.world.ignore_since = True  # X returns the same mention again (as after a truncated poll)
    assert [o.status for o in await started.cycle()] == ["replied"]
    assert await started.cycle() == []
    assert len(started.world.sent) == 1
    assert started.chats.calls == 1
    assert len(started.world.paths("/2/users/me")) == 1  # our account is cached in the state


async def test_ineligible_posts_are_never_queued_and_cost_no_llm_call(started: Env) -> None:
    started.world.mentions = [
        _raw(101, author=ME),
        _raw(102, mention=False),
        _raw(103, "@me  @friend"),
    ]
    assert await started.cycle() == []
    assert started.chats.calls == 0
    assert started.world.sent == []
    assert started.cursor.get() == "103"


# -- skips ------------------------------------------------------------------------------------------------------


async def test_depth_limit_skips_the_thread(started: Env) -> None:
    for _ in range(3):
        started.state.bump_thread("1")
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle(started.options(max_depth=3))
    assert (outcome.status, outcome.reason) == ("skipped", "depth limit")
    assert started.chats.calls == 0
    assert started.world.sent == []
    assert started.reload().status("101") == "skipped"


async def test_foreign_thread_is_skipped_without_llm_call(started: Env) -> None:
    started.world.tweets["1"] = _raw(1, "someone else's post", author="9", parent=None)
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle()
    assert (outcome.status, outcome.reason) == ("skipped", "not our thread")
    assert started.chats.calls == 0
    assert started.world.sent == []
    assert started.sleeps.waits == []


async def test_a_thread_whose_root_cannot_be_read_is_not_ours(started: Env) -> None:
    del started.world.tweets["1"]  # deleted: the chain stops at the comment
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle()
    assert (outcome.status, outcome.reason) == ("skipped", "not our thread")
    assert started.chats.calls == 0


async def test_a_comment_that_is_itself_a_root_is_not_our_thread(started: Env) -> None:
    started.world.mentions = [_raw(101, parent=None, conversation="101")]
    [outcome] = await started.cycle()
    assert (outcome.status, outcome.reason) == ("skipped", "not our thread")


async def test_skipped_comments_are_not_followed_by_a_wait(started: Env) -> None:
    started.world.tweets["1"] = _raw(1, "x", author="9", parent=None)
    started.world.mentions = [_raw(101), _raw(102), _raw(103)]
    assert [o.status for o in await started.cycle()] == ["skipped"] * 3
    assert started.sleeps.waits == []


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (["see https://example.com/x", "still https://example.com/y"], "link"),
        (["ping @someone", "still @someone"], "mention"),
    ],
)
async def test_link_in_reply_is_never_posted(started: Env, script: list[str], reason: str) -> None:
    started.chats.script = list(script)
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle()
    assert (outcome.status, outcome.reason) == ("skipped", reason)
    assert started.world.sent == []
    assert started.chats.calls == 2
    done = started.reload()
    assert done.status("101") == "skipped"
    assert done.replies_in("1") == 0


# -- minimum followers ------------------------------------------------------------------------------------------


async def test_min_followers_zero_never_reads_a_profile(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    await started.cycle()
    assert started.world.paths(PROFILE) == []


async def test_min_followers_uses_the_cache_across_cycles(started: Env) -> None:
    started.world.followers = {"7": 500}
    started.world.mentions = [_raw(101)]
    first = await started.cycle(started.options(min_followers=100))
    assert [o.status for o in first] == ["replied"]
    assert len(started.world.paths(PROFILE)) == 1
    started.world.mentions = [_raw(102)]
    cache = UserCache(started.data_dir / "x_users.json")  # a new process: the file is read
    started.users = cache
    second = await started.cycle(started.options(min_followers=100))
    assert [o.status for o in second] == ["replied"]
    assert len(started.world.paths(PROFILE)) == 1  # no second read


async def test_author_below_min_followers_is_skipped_without_llm_call(started: Env) -> None:
    started.world.followers = {"7": 5}
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle(started.options(min_followers=100))
    assert (outcome.status, outcome.reason) == ("skipped", "followers")
    assert started.chats.calls == 0


# -- failures ---------------------------------------------------------------------------------------------------


async def test_crash_after_sending_is_not_resent(started: Env) -> None:
    started.state.enqueue([_xpost("101")])
    started.state.mark("101", "sending")  # the process died after this was saved and before the reply was recorded
    started.state.save()
    restarted = started.reload()
    assert restarted.status("101") == "sending"
    started.state = restarted
    assert await started.cycle() == []
    assert started.world.sent == []
    assert started.chats.calls == 0
    done = started.reload()
    assert done.status("101") == "failed"
    assert "unknown" in done._done["101"]["reason"]  # noqa: SLF001
    assert done.next_pending() is None


async def test_403_on_reply_is_recorded_and_next_comment_is_answered(started: Env) -> None:
    started.world.post_statuses = [403, 201]
    started.world.mentions = [_raw(101), _raw(102)]
    first, second = await started.cycle()
    assert (first.status, first.reply_id) == ("failed", None)
    assert first.reason
    assert second.status == "replied"
    done = started.reload()
    assert done.status("101") == "failed"
    assert done.status("102") == "replied"
    assert done.replies_in("1") == 1  # a failed reply does not count against the thread
    assert len(started.sleeps.waits) == 1


async def test_a_bug_while_composing_fails_only_that_comment(started: Env) -> None:
    started.chats.script = [RuntimeError("bug")]
    started.world.mentions = [_raw(101), _raw(102)]
    first, second = await started.cycle()
    assert (first.status, second.status) == ("failed", "replied")
    assert first.reason == "unexpected RuntimeError"
    assert len(started.world.sent) == 1
    assert started.reload().status("101") == "failed"


async def test_a_reply_that_raises_while_sending_is_recorded_as_failed(
    started: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_a: object, **_k: object) -> None:  # ruff: ignore[unused-async]
        raise AuthError("no token")

    monkeypatch.setattr(started.mg, "apost", boom)
    started.world.mentions = [_raw(101), _raw(102)]
    outcomes = await started.cycle()
    assert [o.status for o in outcomes] == ["failed", "failed"]
    assert outcomes[0].reason == "no token"
    assert started.reload().status("101") == "failed"


async def test_the_sending_marker_is_on_disk_before_the_post(started: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    real = started.mg.apost

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(started.reload().status("101"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(started.mg, "apost", spy)
    started.world.mentions = [_raw(101)]
    await started.cycle()
    assert seen == ["sending"]


async def test_the_sending_marker_carries_the_conversation_so_a_recovered_reply_counts_toward_the_depth(
    started: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_disk: list[AutoState] = []
    real = started.mg.apost

    async def crash_after_the_marker(*args: Any, **kwargs: Any) -> Any:
        on_disk.append(AutoState.open(started.data_dir, persist=False))  # what a crash right now would leave
        return await real(*args, **kwargs)

    monkeypatch.setattr(started.mg, "apost", crash_after_the_marker)
    started.world.mentions = [_raw(101)]
    await started.cycle()
    left = on_disk[0]
    assert left.replies_in("1") == 0
    assert left.recover_unknown() == ["101"]
    assert left.status("101") == "failed"
    assert left.replies_in("1") == 1  # the reply may be public: it counts toward --max-depth


async def test_a_failing_on_outcome_callback_does_not_stop_the_cycle(started: Env) -> None:
    def explode(_outcome: Outcome) -> None:
        raise RuntimeError("callback bug")

    started.world.mentions = [_raw(101), _raw(102)]
    assert [o.status for o in await started.cycle(on_outcome=explode)] == ["replied", "replied"]


async def test_an_unusable_whoami_stops_the_cycle_before_any_work(
    started: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nobody(*_a: object, **_k: object) -> dict[str, str]:  # ruff: ignore[unused-async]
        return {"id": "", "name": "", "username": ""}

    monkeypatch.setattr("mediaguru.platforms.x.XPlatform.whoami", nobody)
    with pytest.raises(PlatformError):
        await started.cycle()
    assert started.world.paths(rf"/2/users/{ME}/mentions") == []


async def test_bootstrap_page_without_meta_newest_id_sets_the_cursor_and_answers_nothing(env: Env) -> None:
    env.world.mention_pages = [{"data": [_raw(20), _raw(30)]}]  # data, but no meta.newest_id
    assert await env.cycle() == []
    assert env.cursor.get() == "30"  # not seeded with "1": that would answer the whole history next
    assert env.world.sent == []


async def test_a_poll_without_meta_newest_id_moves_the_cursor_to_the_max_post_id(started: Env) -> None:
    started.world.mention_pages = [{"data": [_raw(101), _raw(103), _raw(102)]}]
    assert [o.comment.id for o in await started.cycle()] == ["101", "102", "103"]
    assert started.cursor.get() == "103"


# -- single instance, durable marker, early checks -------------------------------------------------------------


async def test_a_cycle_holds_the_instance_lock_and_gives_it_back(started: Env) -> None:
    held: list[str] = []
    started.world.mentions = [_raw(101)]

    def probe(_outcome: Outcome) -> None:
        try:
            InstanceLock(started.state.lock_path).acquire()
        except ConfigError as exc:
            held.append(str(exc))

    await started.cycle(on_outcome=probe)
    assert len(held) == 1
    assert "another auto_response is running" in held[0]
    with InstanceLock(started.state.lock_path):  # released after the cycle
        pass


async def test_a_second_process_on_the_same_data_dir_is_refused_before_any_request(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    with InstanceLock(started.state.lock_path):  # another process
        with pytest.raises(ConfigError, match="another auto_response is running"):
            await started.cycle()
        with pytest.raises(ConfigError, match="another auto_response is running"):
            await run_forever(started.mg, started.state, started.cursor, started.users, started.options(), rounds=1)
    assert started.world.requests == []
    assert started.world.sent == []


async def test_a_dry_run_does_not_need_the_lock(started: Env) -> None:
    started.world.mentions = [_raw(101)]
    with InstanceLock(started.state.lock_path):
        outcomes = await started.cycle(started.options(dry=True))
    assert [o.status for o in outcomes] == ["dry"]


async def test_run_forever_keeps_the_lock_between_rounds(started: Env) -> None:
    seen: list[bool] = []

    async def sleep(_seconds: float) -> None:  # ruff: ignore[unused-async]
        try:
            InstanceLock(started.state.lock_path).acquire()
        except ConfigError:
            seen.append(True)
        else:
            seen.append(False)

    await run_forever(
        started.mg, started.state, started.cursor, started.users, started.options(),
        chat_factory=started.chats, sleep=sleep, rng=started.rng, rounds=2,
    )  # fmt: skip
    assert seen == [True]
    with InstanceLock(started.state.lock_path):
        pass


async def test_a_real_run_with_a_state_that_does_not_persist_is_refused(started: Env, settings: Settings) -> None:
    started.state = AutoState.open(settings.data_dir, persist=False)
    started.world.mentions = [_raw(101)]
    with pytest.raises(ConfigError, match="persist"):
        await started.cycle()
    with pytest.raises(ConfigError, match="persist"):
        await run_forever(started.mg, started.state, started.cursor, started.users, started.options(), rounds=1)
    assert started.world.requests == []
    assert started.world.sent == []


async def test_a_failed_save_before_the_post_never_posts_and_leaves_the_comment_queued(
    started: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    started.world.mentions = [_raw(101), _raw(102)]
    started.state.bump_attempt("101")  # an earlier transient failure
    real_save = started.state.save
    calls: list[str | None] = []

    def flaky() -> None:
        calls.append(started.state.status("101"))
        if started.state.status("101") == "sending":
            raise OSError("disk full")
        real_save()

    monkeypatch.setattr(started.state, "save", flaky)
    outcomes = await started.cycle()
    assert "sending" in calls
    assert [(o.comment.id, o.status) for o in outcomes] == [("102", "replied")]  # 101 waits for a later cycle
    assert [r["reply"]["in_reply_to_tweet_id"] for r in started.world.sent] == ["102"]
    assert started.state.status("101") is None  # not "sending", so it is not mislabelled failed: unknown later
    assert started.state.prepare_attempts == {"101": 1}  # restored, not reset
    pending = started.state.next_pending()
    assert pending is not None
    assert pending.id == "101"
    monkeypatch.setattr(started.state, "save", real_save)
    assert [(o.comment.id, o.status) for o in await started.cycle()] == [("101", "replied")]
    assert [r["reply"]["in_reply_to_tweet_id"] for r in started.world.sent] == ["102", "101"]


async def test_preflight_with_a_missing_llm_fails_before_any_request(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def unusable(_settings: Settings) -> Any:
        raise ConfigError("LLM provider unavailable: none")

    monkeypatch.setattr(drafting, "default_chat", unusable)
    with pytest.raises(ConfigError, match="LLM provider"):
        await preflight(env.mg, env.state, env.options())
    assert env.world.requests == []
    assert env.state.me is None


async def test_preflight_uses_the_given_chat_factory(env: Env) -> None:
    def unusable(_settings: Settings) -> Any:
        raise ConfigError("no chat")

    with pytest.raises(ConfigError, match="no chat"):
        await preflight(env.mg, env.state, env.options(), chat_factory=unusable)


async def test_preflight_learns_who_we_are_and_saves_it(env: Env) -> None:
    await preflight(env.mg, env.state, env.options(), chat_factory=env.chats)
    assert env.state.me == {"id": ME, "username": "me"}
    assert env.reload().me == {"id": ME, "username": "me"}
    assert env.chats.calls == 0  # only built, never asked


async def test_a_dry_preflight_does_not_save(env: Env) -> None:
    dry = AutoState.open(env.data_dir, persist=False)
    await preflight(env.mg, dry, env.options(dry=True), chat_factory=env.chats)
    assert dry.me is not None
    assert not (env.data_dir / "auto_response").exists()


async def test_preflight_without_a_token_fails_even_when_our_id_is_cached(
    env: Env, settings: Settings, tmp_path: Path
) -> None:
    env.state.set_me(ME, "me")  # nothing would ask X for it
    nobody = MediaGuru(
        settings,
        store=TokenStore(tmp_path / "empty", settings.env),
        http=env.mg._http,  # noqa: SLF001
    )
    with pytest.raises(AuthError):
        await preflight(nobody, env.state, env.options(), chat_factory=env.chats)
    assert env.world.requests == []


async def test_preflight_with_a_token_and_a_cached_id_makes_no_request(env: Env) -> None:
    env.state.set_me(ME, "me")
    await preflight(env.mg, env.state, env.options(), chat_factory=env.chats)
    assert env.world.requests == []


# -- sanitised reasons ------------------------------------------------------------------------------------------

HOSTILE_BODY = "bad \x1b[31mred\x1b]0;x\x07 \u202eevil\u200b\nsecond line\ttab"


def _assert_clean(text: str, *, one_line: bool = True) -> None:
    for bad in ("\x1b", "\x07", "\u202e", "\u200b", *(("\n", "\t") if one_line else ())):
        assert bad not in text


async def test_an_x_error_body_is_sanitised_in_the_outcome_the_state_and_the_log(
    started: Env, caplog: pytest.LogCaptureFixture
) -> None:
    started.world.post_statuses = [403]
    started.world.post_body = HOSTILE_BODY.encode()
    started.world.mentions = [_raw(101)]
    with caplog.at_level(logging.INFO):
        [outcome] = await started.cycle()
    assert outcome.status == "failed"
    assert outcome.reason
    _assert_clean(outcome.reason)
    assert "bad" in outcome.reason
    assert "second line" in outcome.reason
    _assert_clean(caplog.text, one_line=False)
    stored = json.loads((started.data_dir / "auto_response" / "state.json").read_text(encoding="utf-8"))
    _assert_clean(stored["done"]["101"]["reason"])


async def test_an_llm_error_text_is_sanitised_when_the_comment_is_deferred_and_then_failed(
    started: Env, caplog: pytest.LogCaptureFixture
) -> None:
    started.chats.script = [ConfigError(f"LLM request failed: {HOSTILE_BODY}")] * 3
    started.world.mentions = [_raw(101)]
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            outcomes = await started.cycle()
    [outcome] = outcomes
    assert outcome.status == "failed"
    assert outcome.reason
    _assert_clean(outcome.reason)
    assert "LLM request failed" in outcome.reason
    _assert_clean(caplog.text, one_line=False)
    stored = json.loads((started.data_dir / "auto_response" / "state.json").read_text(encoding="utf-8"))
    _assert_clean(stored["done"]["101"]["reason"])


# -- transient errors before the POST ---------------------------------------------------------------------------


async def test_a_transient_lookup_error_keeps_the_comment_queued_and_the_next_one_is_answered(started: Env) -> None:
    started.world.lookup_failures = 1
    started.world.mentions = [_raw(101), _raw(102)]
    outcomes = await started.cycle()
    assert [(o.comment.id, o.status) for o in outcomes] == [("102", "replied")]
    assert started.sleeps.waits == []  # a deferred comment costs no gap
    assert started.state.status("101") is None
    assert started.state.prepare_attempts == {"101": 1}
    assert started.reload().prepare_attempts == {"101": 1}
    retried = await started.cycle()  # a later cycle, the server has recovered
    assert [(o.comment.id, o.status) for o in retried] == [("101", "replied")]
    assert started.state.prepare_attempts == {}
    assert len(started.world.sent) == 2


async def test_three_transient_failures_mark_the_comment_failed(started: Env) -> None:
    started.world.lookup_failures = 99
    started.world.mentions = [_raw(101)]
    assert await started.cycle() == []
    assert await started.cycle() == []
    assert started.reload().prepare_attempts == {"101": 2}
    [outcome] = await started.cycle()
    assert outcome.status == "failed"
    assert outcome.reason
    assert "503" in outcome.reason or "failed" in outcome.reason
    done = started.reload()
    assert done.status("101") == "failed"
    assert done.prepare_attempts == {}
    assert done.next_pending() is None
    assert started.world.sent == []


async def test_an_llm_failure_is_retried_like_a_transient_error(started: Env) -> None:
    started.chats.script = [ConfigError("LLM request failed: down")]
    started.world.mentions = [_raw(101)]
    assert await started.cycle() == []
    assert started.state.prepare_attempts == {"101": 1}
    assert started.world.sent == []
    [outcome] = await started.cycle()
    assert outcome.status == "replied"
    assert started.state.prepare_attempts == {}


async def test_three_llm_failures_mark_the_comment_failed_with_the_error(started: Env) -> None:
    started.chats.script = [ConfigError("LLM request failed: down")] * 3
    started.world.mentions = [_raw(101)]
    assert await started.cycle() == []
    assert await started.cycle() == []
    [outcome] = await started.cycle()
    assert (outcome.status, outcome.reason) == ("failed", "LLM request failed: down")


async def test_a_non_retryable_lookup_error_fails_at_once(started: Env) -> None:
    started.world.lookup_failures = 1
    started.world.lookup_status = 400
    started.world.mentions = [_raw(101)]
    [outcome] = await started.cycle()
    assert outcome.status == "failed"
    assert started.state.prepare_attempts == {}


async def test_a_failed_post_is_never_retried(started: Env) -> None:
    started.world.post_statuses = [503]  # transient for X, but the reply may be public: never sent again
    started.world.mentions = [_raw(101)]
    started.world.ignore_since = True
    [outcome] = await started.cycle()
    assert outcome.status == "failed"
    assert await started.cycle() == []
    assert len(started.world.sent) == 1
    assert started.state.prepare_attempts == {}


# -- the cursor -----------------------------------------------------------------------------------------------


async def test_empty_poll_does_not_rewrite_the_cursor(started: Env) -> None:
    before = started.cursor_path.stat().st_mtime_ns
    content = started.cursor_path.read_text(encoding="utf-8")
    assert await started.cycle() == []
    assert started.cursor_path.stat().st_mtime_ns == before
    assert started.cursor_path.read_text(encoding="utf-8") == content


async def test_the_cursor_moves_only_after_the_state_is_saved(started: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    started.world.mentions = [_raw(101)]
    order: list[str] = []
    real_advance = started.cursor.advance

    def advance(newest: str) -> None:
        order.append(f"advance, queued on disk: {started.reload().next_pending() is not None}")
        real_advance(newest)

    monkeypatch.setattr(started.cursor, "advance", advance)
    await started.cycle()
    assert order == ["advance, queued on disk: True"]


# -- bounded retries --------------------------------------------------------------------------------------------


def _page(*ids: int, more: bool = True) -> dict[str, Any]:
    meta: dict[str, Any] = {"newest_id": str(max(ids))}
    if more:
        meta["next_token"] = "more"
    return {"data": [_raw(i) for i in ids], "meta": meta}


async def test_three_truncated_polls_advance_the_cursor_with_a_warning(
    started: Env, caplog: pytest.LogCaptureFixture
) -> None:
    started.world.mention_pages = [_page(101), _page(102), _page(103)]
    source = MentionsSource(max_pages=1)
    await started.cycle(started.options(source))
    assert (started.cursor.get(), started.state.truncated_polls) == ("50", 1)
    await started.cycle(started.options(source))
    assert (started.cursor.get(), started.state.truncated_polls) == ("50", 2)
    assert started.reload().truncated_polls == 2  # persisted
    with caplog.at_level(logging.WARNING, logger="mediaguru.pipelines.auto_response"):
        outcomes = await started.cycle(started.options(source))
    assert [o.status for o in outcomes] == ["replied"]
    assert len(started.world.sent) == 3  # one reply per poll: 101, 102, 103
    assert started.cursor.get() == "103"
    assert started.state.truncated_polls == 0
    assert started.reload().truncated_polls == 0
    [warning] = [r.getMessage() for r in caplog.records if r.name == "mediaguru.pipelines.auto_response"]
    assert "50..103" in warning


async def test_a_clean_poll_resets_the_truncation_counter(started: Env) -> None:
    started.world.mention_pages = [_page(101), _page(102), _page(103, more=False), _page(104)]
    source = MentionsSource(max_pages=1)
    for _ in range(2):
        await started.cycle(started.options(source))
    assert started.state.truncated_polls == 2
    await started.cycle(started.options(source))  # a clean poll: the cursor moves normally
    assert (started.cursor.get(), started.state.truncated_polls) == ("103", 0)
    await started.cycle(started.options(source))  # truncated again: counts from one, does not advance
    assert (started.cursor.get(), started.state.truncated_polls) == ("103", 1)


def _timeline_world(env: Env) -> None:
    env.state.timeline_started = True
    env.state.reply_counts = {"2": 4}
    env.world.tweets["2"] = _raw(2, "post", author=ME, parent=None, conversation="2")
    env.world.timeline = [env.world.tweets["2"] | {"public_metrics": {"reply_count": 6}}]
    env.world.search = {"2": [_raw(70, parent="2", conversation="2")]}  # one reply found for a growth of two


async def test_incomplete_timeline_post_is_accepted_after_three_attempts(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _timeline_world(env)
    options = env.options(TimelineSource())
    for attempt in (1, 2):
        await env.cycle(options)
        assert env.state.reply_counts == {"2": 4}  # the old count is kept, so the search is repeated
        assert env.state.search_attempts == {"2": attempt}
        assert env.reload().search_attempts == {"2": attempt}
    with caplog.at_level(logging.WARNING, logger="mediaguru.pipelines.auto_response"):
        await env.cycle(options)
    assert env.state.reply_counts == {"2": 6}
    assert env.state.search_attempts == {}
    assert env.reload().reply_counts == {"2": 6}
    assert "accepting reply count 6 of 2 after 3 incomplete searches" in caplog.text
    assert len(env.world.sent) == 1  # the reply found every time was answered once


async def test_a_complete_search_resets_the_attempts(env: Env) -> None:
    _timeline_world(env)
    options = env.options(TimelineSource())
    await env.cycle(options)
    assert env.state.search_attempts == {"2": 1}
    env.world.search = {"2": [_raw(70, parent="2", conversation="2"), _raw(71, parent="2", conversation="2")]}
    await env.cycle(options)
    assert env.state.reply_counts == {"2": 6}
    assert env.state.search_attempts == {}


async def test_dry_cycle_does_not_merge_the_reply_counts(env: Env, settings: Settings) -> None:
    dry_state = AutoState.open(settings.data_dir, persist=False)
    env.state = dry_state
    env.world.tweets["2"] = _raw(2, "post", author=ME, parent=None, conversation="2")
    env.world.timeline = [env.world.tweets["2"] | {"public_metrics": {"reply_count": 1}}]
    env.world.search = {"2": [_raw(70, parent="2", conversation="2")]}
    options = env.options(TimelineSource(preview=True), dry=True)
    outcomes = await env.cycle(options)
    assert [o.status for o in outcomes] == ["dry"]
    assert dry_state.reply_counts == {}
    assert dry_state.timeline_started is False


# -- dry run ----------------------------------------------------------------------------------------------------


async def test_dry_run_sends_nothing_writes_no_files_and_does_not_sleep(env: Env, settings: Settings) -> None:
    env.world.mentions = [_raw(101), _raw(102)]
    env.state = AutoState.open(settings.data_dir, persist=False)
    env.cursor = CursorStore(env.cursor_path, persist=False)
    env.users = UserCache(settings.data_dir / "x_users.json", persist=False)
    options = env.options(MentionsSource(preview=True), dry=True, min_followers=10)
    env.world.followers = {"7": 99}
    outcomes = await env.cycle(options)
    assert [(o.status, o.reply, o.reply_id) for o in outcomes] == [("dry", REPLY, None)] * 2
    assert env.world.sent == []
    assert env.sleeps.waits == []
    assert not (settings.data_dir / "auto_response").exists()
    assert not env.cursor_path.exists()
    assert not (settings.data_dir / "x_users.json").exists()
    assert await env.cycle(options) == []  # the same preview again: those comments were seen by this process
    assert len(env.world.sent) == 0


async def test_dry_run_never_saves_even_with_persistent_objects(env: Env) -> None:
    env.world.mentions = [_raw(101)]
    env.cursor.advance("50")
    before = env.cursor_path.read_text(encoding="utf-8")
    outcomes = await env.cycle(env.options(dry=True))
    assert [o.status for o in outcomes] == ["dry"]
    assert not (env.data_dir / "auto_response").exists()
    assert env.cursor_path.read_text(encoding="utf-8") == before
    assert env.world.sent == []


async def test_dry_run_with_persistent_objects_does_not_write_the_user_cache(env: Env) -> None:
    env.cursor.advance("50")
    env.world.followers = {"7": 99}
    env.world.mentions = [_raw(101)]
    outcomes = await env.cycle(env.options(dry=True, min_followers=10))
    assert [o.status for o in outcomes] == ["dry"]
    assert not (env.data_dir / "x_users.json").exists()


# -- the loop ---------------------------------------------------------------------------------------------------


async def test_run_forever_sleeps_interval_between_rounds_and_survives_a_failing_round(started: Env) -> None:
    started.world.me_failures = 1  # round 1 cannot even learn who we are
    started.world.mentions = [_raw(101)]
    rounds: list[list[Outcome]] = []
    await run_forever(
        started.mg,
        started.state,
        started.cursor,
        started.users,
        started.options(interval=600.0),
        chat_factory=started.chats,
        sleep=started.sleeps,
        rng=started.rng,
        rounds=3,
        on_round=rounds.append,
    )
    assert started.sleeps.waits == [600.0, 600.0]
    assert [[o.status for o in r] for r in rounds] == [[], ["replied"], []]


async def test_run_forever_survives_a_failing_on_round_callback(started: Env) -> None:
    def explode(_outcomes: list[Outcome]) -> None:
        raise RuntimeError("callback bug")

    await run_forever(
        started.mg, started.state, started.cursor, started.users, started.options(),
        chat_factory=started.chats, sleep=started.sleeps, rng=started.rng, rounds=2, on_round=explode,
    )  # fmt: skip
    assert started.sleeps.waits == [600.0]
