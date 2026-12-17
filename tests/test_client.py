"""Tests for ``mediaguru.client`` using an in-test FakePlatform (the real platforms are tested elsewhere)."""

from __future__ import annotations

import asyncio
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from mediaguru import MediaGuru, Settings, client as client_mod, platforms
from mediaguru.errors import AuthError, ConfigError, PlatformError, ValidationError
from mediaguru.models import Post, PostResult
from mediaguru.platforms.base import AuthRequest, Platform
from mediaguru.tokens import Token, TokenStore


class Fake(Platform):
    """Configurable platform; ``log`` is shared per test through ``world``."""

    world: dict = {}

    def __init__(self, settings: Settings, name: str) -> None:
        super().__init__(settings)
        self.name = name
        self.title = name.upper()

    @property
    def w(self) -> dict:
        return self.world

    def validate(self, post: Post) -> list[str]:
        limit = self.w.get("limit", {}).get(self.name, 10_000)
        return ["too long"] if len(post.text) > limit else []

    def authorize(self) -> AuthRequest:
        self.settings.credentials(self.name)
        n = len(self.w["log"])
        self.w["log"].append(("authorize", self.name))
        return AuthRequest(url=f"https://auth/{self.name}", state=f"state{n}", verifier=f"ver{n}")

    async def exchange(self, http: httpx.AsyncClient, code: str, verifier: str) -> Token:
        self.w["log"].append(("exchange", self.name, code, verifier))
        err = self.w.get("exchange_error")
        if err:
            raise err
        return Token("new-access", "new-refresh", 9e12)

    async def refresh(self, http: httpx.AsyncClient, token: Token) -> Token:
        self.w["log"].append(("refresh", self.name, token.refresh_token))
        await asyncio.sleep(0)
        if err := self.w.get("refresh_error"):
            raise err
        return Token("refreshed", "rotated", 9e12)

    async def publish(self, http: httpx.AsyncClient, token: Token, post: Post) -> PostResult:
        self.w["log"].append(("publish", self.name, post.text, post.reply_to, token.access_token))
        fail = self.w.get("publish_error", {}).get(self.name)
        if fail:
            raise fail
        n = sum(1 for e in self.w["log"] if e[0] == "publish")
        return PostResult(self.name, ok=True, id=f"{self.name}-{n}", url=f"https://u/{n}")

    async def delete(self, http: httpx.AsyncClient, token: Token, post_id: str) -> None:
        self.w["log"].append(("delete", self.name, post_id))
        if err := self.w.get("delete_error"):
            raise err

    async def whoami(self, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        if err := self.w.get("whoami_error"):
            raise err
        return {"id": "1", "name": f"{self.name}-user"}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict:
    w: dict = {"log": []}
    Fake.world = w

    def build(name: str, settings: Settings) -> Platform:
        if name not in ("x", "linkedin"):  # ruff: ignore[literal-membership]
            raise ConfigError(f"unknown platform {name!r}")
        return Fake(settings, name)

    monkeypatch.setattr(platforms, "build", build)
    return w


@pytest.fixture
def mg(settings: Settings, authorized: TokenStore, world: dict) -> MediaGuru:
    return MediaGuru(
        settings,
        store=authorized,
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
    )


def publishes(world: dict) -> list[tuple]:
    return [e for e in world["log"] if e[0] == "publish"]


# ------------------------------------------------------------------ posting


async def test_posts_to_both_platforms_concurrently(mg: MediaGuru, world: dict) -> None:
    gate = asyncio.Event()
    started: list[str] = []
    orig = Fake.publish

    async def slow(self: Fake, http, token, post):
        started.append(self.name)
        if len(started) == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), 1)  # deadlocks (timeout) if platforms were sequential
        return await orig(self, http, token, post)

    Fake.publish = slow  # type: ignore[method-assign]
    try:
        report = await mg.apost("hello")
    finally:
        Fake.publish = orig  # type: ignore[method-assign]
    assert report.ok
    assert [r.platform for r in report.results] == ["x", "linkedin"]


async def test_one_failure_does_not_stop_the_other(mg: MediaGuru, world: dict) -> None:
    world["publish_error"] = {"x": PlatformError("HTTP 500", status=500)}
    report = await mg.apost("hello")
    assert not report.ok
    assert report.any_ok
    assert report["x"].error == "HTTP 500"
    assert report["linkedin"].ok


async def test_unexpected_exception_becomes_sentinel_without_message(mg: MediaGuru, world: dict) -> None:
    world["publish_error"] = {"x": RuntimeError("token=SECRET")}
    report = await mg.apost("hello")
    assert report["x"].error == "unexpected RuntimeError"
    assert "SECRET" not in str(report.to_dict())
    assert report["linkedin"].ok


async def test_history_written_for_every_platform(mg: MediaGuru, world: dict) -> None:
    world["publish_error"] = {"x": PlatformError("nope")}
    await mg.apost("hello history")
    entries = mg.history.recent()
    assert {(e["platform"], e["ok"]) for e in entries} == {("x", False), ("linkedin", True)}
    assert all(e["text"] == "hello history" for e in entries)


async def test_to_selects_and_dedupes(mg: MediaGuru, world: dict) -> None:
    report = await mg.apost("hi", to=["linkedin", "linkedin"])
    assert [r.platform for r in report.results] == ["linkedin"]
    assert len(publishes(world)) == 1


async def test_unknown_platform_sends_nothing(mg: MediaGuru, world: dict) -> None:
    with pytest.raises(ConfigError):
        await mg.apost("hi", to=["x", "mastodon"])
    assert not publishes(world)


async def test_validation_error_sends_nothing(mg: MediaGuru, world: dict) -> None:
    world["limit"] = {"x": 3}
    with pytest.raises(ValidationError, match="X: too long"):
        await mg.apost("long text")
    assert not publishes(world)


async def test_missing_token_for_one_platform_sends_nothing(mg: MediaGuru, world: dict) -> None:
    mg.store.delete("linkedin")
    with pytest.raises(AuthError, match="mediaguru auth linkedin"):
        await mg.apost("hi")
    assert not publishes(world)


async def test_empty_post_is_a_validation_error(mg: MediaGuru, world: dict) -> None:
    for blank in ("", "   \n"):
        with pytest.raises(ValidationError, match="empty post"):
            await mg.apost(blank)
    with pytest.raises(ValidationError, match="empty post"):
        await mg.apost(Post(text=""))
    assert not publishes(world)


async def test_empty_text_with_media_is_allowed(mg: MediaGuru, world: dict, tmp_path: Path) -> None:
    img = tmp_path / "a.png"
    img.write_bytes(b"png")
    report = await mg.apost("", img, alt="an image")
    assert report.ok
    assert publishes(world)[0][2] == ""  # ruff: ignore[compare-to-empty-string]


async def test_no_platform_selected(settings: Settings, authorized: TokenStore, world: dict) -> None:
    s = Settings(data_dir=settings.data_dir, env=settings.env, platforms=())
    with pytest.raises(ValidationError, match="no platform"):
        await MediaGuru(s, store=authorized).apost("hi")


async def test_dry_run_sends_nothing_but_checks_token(mg: MediaGuru, world: dict) -> None:
    report = await mg.apost("hi", dry_run=True)
    assert report.ok
    assert all(r.dry_run for r in report.results)
    assert not publishes(world)
    assert mg.history.recent() == []
    mg.store.delete("x")
    with pytest.raises(AuthError):
        await mg.apost("hi", dry_run=True)


async def test_dry_run_still_validates(mg: MediaGuru, world: dict) -> None:
    world["limit"] = {"linkedin": 1}
    with pytest.raises(ValidationError):
        await mg.apost("abc", dry_run=True)


async def test_accepts_prebuilt_post_and_reply_to(mg: MediaGuru, world: dict) -> None:
    await mg.apost(Post("hi", reply_to="42"), to=["x"])
    assert publishes(world)[0][3] == "42"


def test_build_post_variants(mg: MediaGuru, tmp_path: Path) -> None:
    a, b = tmp_path / "a.png", tmp_path / "b.jpg"
    a.write_bytes(b"1")
    b.write_bytes(b"1")
    one = mg.build_post("t", a, alt="alt", visibility="CONNECTIONS")
    assert one.media[0].alt == "alt"
    assert one.visibility.value == "CONNECTIONS"
    many = mg.build_post("t", [str(a), b])
    assert [m.path.name for m in many.media] == ["a.png", "b.jpg"]
    assert mg.build_post("t", media=one.media[0]).media == one.media
    with pytest.raises(ValidationError):
        mg.build_post("t", tmp_path / "missing.png")


# ------------------------------------------------------------------ tokens


async def test_expired_token_is_refreshed_and_persisted(mg: MediaGuru, world: dict) -> None:
    mg.store.put("x", Token("old", "r1", expires_at=1.0))
    report = await mg.apost("hi", to=["x"])
    assert report.ok
    assert publishes(world)[0][4] == "refreshed"
    saved = mg.store.get("x")
    assert saved
    assert saved.access_token == "refreshed"
    assert saved.refresh_token == "rotated"


async def test_concurrent_posts_refresh_only_once(mg: MediaGuru, world: dict) -> None:
    mg.store.put("x", Token("old", "r1", expires_at=1.0))
    await asyncio.gather(*(mg.apost(f"t{i}", to=["x"]) for i in range(4)))
    assert sum(1 for e in world["log"] if e[0] == "refresh") == 1
    assert all(e[4] == "refreshed" for e in publishes(world))


async def test_expired_token_without_refresh_token(mg: MediaGuru, world: dict) -> None:
    mg.store.put("linkedin", Token("old", None, expires_at=1.0))
    report = await mg.apost("hi")
    assert not report["linkedin"].ok
    assert "run `mediaguru auth linkedin`" in (report["linkedin"].error or "")
    assert report["x"].ok
    assert not any(e[0] == "refresh" for e in world["log"])


async def test_refresh_rejected_becomes_sentinel(mg: MediaGuru, world: dict) -> None:
    mg.store.put("x", Token("old", "r1", expires_at=1.0))
    world["refresh_error"] = AuthError("refresh rejected")
    report = await mg.apost("hi")
    assert report["x"].error == "refresh rejected"
    assert report["linkedin"].ok


async def test_refresh_waits_for_a_lock_held_by_another_thread(mg: MediaGuru, world: dict) -> None:
    mg.store.put("x", Token("old", "r1", expires_at=1.0))
    lock = client_mod._refresh_lock("x")
    assert client_mod._refresh_lock("x") is lock
    assert client_mod._refresh_lock("linkedin") is not lock
    lock.acquire()  # e.g. the CLI thread is refreshing right now
    try:
        task = asyncio.create_task(mg.apost("hi", to=["x"]))
        await asyncio.sleep(0.1)
        assert not task.done()
        assert not any(e[0] == "refresh" for e in world["log"])
        # the other thread finished and stored a fresh token: we must re-read it, not refresh again
        mg.store.put("x", Token("theirs", "r2", expires_at=9e12))
    finally:
        lock.release()
    assert (await asyncio.wait_for(task, 2)).ok
    assert not any(e[0] == "refresh" for e in world["log"])
    assert publishes(world)[0][4] == "theirs"


async def test_cancelled_waiter_does_not_leak_the_lock(mg: MediaGuru) -> None:
    mg.store.put("x", Token("old", "r1", expires_at=1.0))
    lock = client_mod._refresh_lock("x")
    lock.acquire()
    task = asyncio.create_task(mg.apost("hi", to=["x"]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    lock.release()
    assert lock.acquire(blocking=False)
    lock.release()


# ------------------------------------------------------------------ delete / status


async def test_delete_ok_and_failures(mg: MediaGuru, world: dict) -> None:
    res = await mg.adelete("x", "123")
    assert res.ok
    assert res.id == "123"
    world["delete_error"] = PlatformError("HTTP 404", status=404)
    assert (await mg.adelete("x", "123")).error == "HTTP 404"
    world["delete_error"] = ValueError("secret")
    bad = await mg.adelete("x", "123")
    assert bad.error == "unexpected ValueError"
    mg.store.delete("x")
    with pytest.raises(AuthError):
        await mg.adelete("x", "1")
    with pytest.raises(ConfigError):
        await mg.adelete("mastodon", "1")


async def test_delete_refreshes_expired_token(mg: MediaGuru, world: dict) -> None:
    mg.store.put("x", Token("old", "r", expires_at=1.0))
    assert (await mg.adelete("x", "1")).ok
    assert any(e[0] == "refresh" for e in world["log"])


async def test_status_reports_everything_and_never_raises(
    settings: Settings, authorized: TokenStore, world: dict
) -> None:
    mg = MediaGuru(
        settings,
        store=authorized,
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
    )
    st = await mg.astatus()
    assert st["x"] == {"credentials": True, "authorized": True, "account": {"id": "1", "name": "x-user"}, "error": None}
    world["whoami_error"] = PlatformError("HTTP 401")
    assert (await mg.astatus())["x"]["error"] == "HTTP 401"
    world["whoami_error"] = KeyError("boom")
    assert (await mg.astatus())["x"]["error"] == "unexpected KeyError"
    del world["whoami_error"]
    mg.store.delete("linkedin")
    no_env = Settings(data_dir=settings.data_dir, max_retries=0, env={"X_CLIENT_ID": "i"})
    mg2 = MediaGuru(no_env, store=authorized, http=mg._http)
    st2 = await mg2.astatus()
    assert st2["x"]["credentials"] is False
    assert "X_CLIENT_SECRET" in str(st2["x"]["error"])
    assert st2["linkedin"]["authorized"] is False


# ------------------------------------------------------------------ OAuth


async def test_auth_flow_persists_token(mg: MediaGuru, world: dict) -> None:
    mg.store.delete("x")
    req = mg.begin_auth("x")
    assert req.url == "https://auth/x"
    token = await mg.acomplete_auth("x", "the-code", req.state)
    assert token.access_token == "new-access"
    assert ("exchange", "x", "the-code", req.verifier) in world["log"]
    stored = mg.store.get("x")
    assert stored
    assert stored.access_token == "new-access"


async def test_auth_state_is_single_use(mg: MediaGuru) -> None:
    req = mg.begin_auth("x")
    await mg.acomplete_auth("x", "c", req.state)
    with pytest.raises(AuthError, match="unknown or expired"):
        await mg.acomplete_auth("x", "c", req.state)


async def test_auth_unknown_state_and_wrong_platform(mg: MediaGuru) -> None:
    with pytest.raises(AuthError):
        await mg.acomplete_auth("x", "c", "nope")
    req = mg.begin_auth("x")
    with pytest.raises(AuthError):
        await mg.acomplete_auth("linkedin", "c", req.state)


async def test_auth_state_expires(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "time", lambda: now[0])
    req = mg.begin_auth("x")
    now[0] += client_mod.PENDING_TTL + 1
    with pytest.raises(AuthError):
        await mg.acomplete_auth("x", "c", req.state)


def test_begin_auth_purges_expired_states(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "time", lambda: now[0])
    first = mg.begin_auth("x")
    now[0] += client_mod.PENDING_TTL + 1
    second = mg.begin_auth("linkedin")
    assert list(mg._pending) == [second.state]
    assert first.state not in mg._pending


def test_pending_state_is_per_instance(mg: MediaGuru, settings: Settings, authorized: TokenStore) -> None:
    req = mg.begin_auth("x")
    other = MediaGuru(settings, store=authorized)
    assert req.state not in other._pending


async def test_auth_exchange_errors_are_auth_errors_and_nothing_saved(mg: MediaGuru, world: dict) -> None:
    mg.store.delete("x")
    world["exchange_error"] = PlatformError("HTTP 400")
    req = mg.begin_auth("x")
    with pytest.raises(AuthError, match="HTTP 400"):
        await mg.acomplete_auth("x", "c", req.state)
    assert mg.store.get("x") is None
    world["exchange_error"] = AuthError("bad code")
    req = mg.begin_auth("x")
    with pytest.raises(AuthError, match="bad code"):
        await mg.acomplete_auth("x", "c", req.state)


def test_begin_auth_requires_credentials(world: dict, tmp_path: Path) -> None:
    mg = MediaGuru(Settings(data_dir=tmp_path, env={}), store=TokenStore(tmp_path, {}))
    with pytest.raises(ConfigError):
        mg.begin_auth("x")
    assert mg._pending == {}


# ------------------------------------------------------------------ platform cache / http scope


def test_platform_is_cached_and_unknown_raises(mg: MediaGuru) -> None:
    assert mg.platform("x") is mg.platform("x")
    with pytest.raises(ConfigError):
        mg.platform("mastodon")


async def test_owns_and_closes_temporary_client(settings: Settings, authorized: TokenStore, world: dict) -> None:
    mg = MediaGuru(settings, store=authorized)
    seen: list[httpx.AsyncClient] = []
    orig = Fake.publish

    async def spy(self: Fake, http, token, post):
        seen.append(http)
        return await orig(self, http, token, post)

    Fake.publish = spy  # type: ignore[method-assign]
    try:
        await mg.apost("hi", to=["x"])
    finally:
        Fake.publish = orig  # type: ignore[method-assign]
    assert seen[0].is_closed
    assert mg._http is None


async def test_injected_client_stays_open(mg: MediaGuru) -> None:
    await mg.apost("hi")
    assert mg._http is not None
    assert not mg._http.is_closed


# ------------------------------------------------------------------ threads


@pytest.fixture
def split_stub(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Install tiny stand-ins for the sibling modules ``athread`` imports lazily."""
    calls: list[tuple] = []

    def split_thread(text: str, *, limit: int = 280, length: Callable[[str], int] = len) -> list[str]:
        calls.append((text, limit, length))
        return text.split("|")

    markup = types.ModuleType("mediaguru.markup")
    markup.split_thread = split_thread  # type: ignore[attr-defined]
    xmod = types.ModuleType("mediaguru.platforms.x")
    xmod.x_weighted_length = lambda t: len(t)  # type: ignore[attr-defined]  # ruff: ignore[unnecessary-lambda]
    monkeypatch.setitem(sys.modules, "mediaguru.markup", markup)
    monkeypatch.setitem(sys.modules, "mediaguru.platforms.x", xmod)
    return calls


async def test_thread_chains_replies(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    reports = await mg.athread("a|b|c", limit=100)
    assert [r.ok for r in reports] == [True, True, True]
    pubs = publishes(world)
    assert [p[2] for p in pubs] == ["a", "b", "c"]
    assert [p[3] for p in pubs] == [None, "x-1", "x-2"]
    assert all(p[1] == "x" for p in pubs)
    assert split_stub[0][1] == 100


async def test_thread_stops_at_first_failure(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    orig = Fake.publish
    count = {"n": 0}

    async def flaky(self: Fake, http, token, post):
        count["n"] += 1
        if count["n"] == 2:
            raise PlatformError("HTTP 500")
        return await orig(self, http, token, post)

    Fake.publish = flaky  # type: ignore[method-assign]
    try:
        reports = await mg.athread("a|b|c")
    finally:
        Fake.publish = orig  # type: ignore[method-assign]
    assert [r.ok for r in reports] == [True, False]
    assert count["n"] == 2


async def test_thread_dry_run_validates_all_parts(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    reports = await mg.athread("a|b|c", dry_run=True)
    assert len(reports) == 3
    assert all(r.results[0].dry_run for r in reports)
    assert not publishes(world)


async def test_thread_validation_is_up_front(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    world["limit"] = {"x": 2}
    with pytest.raises(ValidationError, match="part 2"):
        await mg.athread("a|bbbb")
    assert not publishes(world)


async def test_thread_rejects_other_platforms_and_empty(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    with pytest.raises(ValidationError, match="only supported on X"):
        await mg.athread("a|b", to=["x", "linkedin"])
    with pytest.raises(ValidationError, match="empty thread"):
        await mg.athread("  ")
    assert await mg.athread("a", to=["x", "x"], dry_run=True)


async def test_thread_requires_token(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    mg.store.delete("x")
    with pytest.raises(AuthError):
        await mg.athread("a|b")
    assert not publishes(world)


async def test_thread_stops_when_id_missing(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    async def no_id(self: Fake, http, token, post):  # ruff: ignore[unused-async]
        return PostResult("x", ok=True)

    orig = Fake.publish
    Fake.publish = no_id  # type: ignore[method-assign]
    try:
        reports = await mg.athread("a|b")
    finally:
        Fake.publish = orig  # type: ignore[method-assign]
    assert len(reports) == 1


def test_blocking_thread(mg: MediaGuru, world: dict, split_stub: list[tuple]) -> None:
    assert len(mg.thread("a|b")) == 2


# ------------------------------------------------------------------ sync wrappers


def test_sync_wrappers(settings: Settings, authorized: TokenStore, world: dict) -> None:
    mg = MediaGuru(settings, store=authorized)  # no injected client: each call owns its own loop + client
    assert mg.post("hi").ok
    assert mg.delete("x", "1").ok
    assert mg.status()["x"]["authorized"] is True
    authorized.delete("x")
    req = mg.begin_auth("x")
    assert mg.complete_auth("x", "c", req.state).access_token == "new-access"


async def test_sync_wrapper_inside_running_loop_raises(mg: MediaGuru, world: dict) -> None:  # ruff: ignore[unused-async]
    with pytest.raises(RuntimeError, match="loop is already running"):
        mg.post("hi")
    assert not publishes(world)  # coroutine was closed, never ran


def test_module_run_closes_coroutine_cleanly() -> None:
    async def noop() -> int:  # ruff: ignore[unused-async]
        return 3

    assert client_mod._run(noop()) == 3


def test_pending_authorizations_are_capped(mg: MediaGuru) -> None:
    states = [mg.begin_auth("x").state for _ in range(client_mod.MAX_PENDING + 10)]
    assert len(mg._pending) == client_mod.MAX_PENDING
    assert states[0] not in mg._pending
    assert states[-1] in mg._pending


# ------------------------------------------------------------------ 401 => refresh once (access token age unknown)


def _reject_old_token(monkeypatch: pytest.MonkeyPatch) -> None:
    orig = Fake.publish

    async def publish(self: Fake, http, token, post):
        if token.access_token == "old":
            raise PlatformError("POST /2/tweets -> HTTP 401", status=401)
        return await orig(self, http, token, post)

    monkeypatch.setattr(Fake, "publish", publish)


async def test_401_with_refresh_token_refreshes_once_and_retries(
    mg: MediaGuru, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reject_old_token(monkeypatch)
    mg.store.put("x", Token("old", "r1", expires_at=None))  # e.g. X_ACCESS_TOKEN from env: age unknown
    report = await mg.apost("hi", to=["x"])
    assert report.ok
    assert sum(1 for e in world["log"] if e[0] == "refresh") == 1
    assert [e[4] for e in publishes(world)] == ["refreshed"]  # the rejected "old" attempt raised before logging
    saved = mg.store.get("x")
    assert saved
    assert saved.refresh_token == "rotated"


async def test_401_without_refresh_token_is_a_plain_failure(
    mg: MediaGuru, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reject_old_token(monkeypatch)
    mg.store.put("x", Token("old", None, expires_at=None))
    report = await mg.apost("hi", to=["x"])
    assert not report["x"].ok
    assert not any(e[0] == "refresh" for e in world["log"])


async def test_401_after_refresh_does_not_loop(mg: MediaGuru, world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    async def always_401(self: Fake, http, token, post):
        await asyncio.sleep(0)
        raise PlatformError("HTTP 401", status=401)

    monkeypatch.setattr(Fake, "publish", always_401)
    mg.store.put("x", Token("old", "r1", expires_at=None))
    report = await mg.apost("hi", to=["x"])
    assert not report["x"].ok
    assert sum(1 for e in world["log"] if e[0] == "refresh") == 1  # exactly one refresh, one retry


async def test_whoami_and_delete_also_retry_on_401(mg: MediaGuru, world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def delete(self: Fake, http, token, post_id):
        await asyncio.sleep(0)
        calls.append(token.access_token)
        if token.access_token == "old":
            raise PlatformError("HTTP 401", status=401)

    monkeypatch.setattr(Fake, "delete", delete)
    mg.store.put("x", Token("old", "r1", expires_at=None))
    assert (await mg.adelete("x", "1")).ok
    assert calls == ["old", "refreshed"]


async def test_post_thread_sends_the_chunks_as_they_are(mg: MediaGuru, world: dict) -> None:
    reports = await mg.apost_thread(["one", " ", "two"])
    assert [r.ok for r in reports] == [True, True]
    assert [(p[2], p[3]) for p in publishes(world)] == [("one", None), ("two", "x-1")]


async def test_post_thread_attaches_the_media_to_the_first_post_only(
    mg: MediaGuru, world: dict, tmp_path: Path
) -> None:
    img = tmp_path / "a.png"
    img.write_bytes(b"png")
    seen: list[int] = []
    real = mg.build_post

    def spy(text: str, media: Any = None, **kw: Any) -> Any:
        post = real(text, media, **kw)
        seen.append(len(post.media))
        return post

    mg.build_post = spy  # type: ignore[method-assign]
    reports = await mg.apost_thread(["one", "two"], media=[img], alt="an image")
    assert [r.ok for r in reports] == [True, True]
    assert seen == [1]  # built once, for the first tweet; the others are plain


async def test_post_thread_rejects_empty(mg: MediaGuru, world: dict) -> None:
    with pytest.raises(ValidationError, match="empty thread"):
        await mg.apost_thread(["", "  "])


# ------------------------------------------------------------------ acall (authenticated call)


async def test_acall_runs_op_with_a_fresh_token(make_mg: Callable[..., MediaGuru]) -> None:
    seen: list[str] = []

    async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> str:
        await asyncio.sleep(0)
        seen.append(f"{p.name}:{token.access_token}")
        return "done"

    assert await make_mg(lambda _r: httpx.Response(200)).acall("x", op) == "done"
    assert seen == ["x:x-access"]


async def test_acall_refreshes_once_on_401(make_mg: Callable[..., MediaGuru]) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "r2", "expires_in": 7200})
        if request.headers["Authorization"] == "Bearer x-access":
            return httpx.Response(401, json={"title": "Unauthorized"})
        return httpx.Response(200, json={"data": {"id": "1", "username": "me"}})

    mg = make_mg(handler)

    async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        return await p.whoami(http, token)  # type: ignore[attr-defined]

    assert (await mg.acall("x", op))["username"] == "me"
    assert calls == ["/2/users/me", "/2/oauth2/token", "/2/users/me"]
    stored = mg.store.get("x")
    assert stored is not None
    assert stored.access_token == "renewed"


async def test_acall_without_token_raises_auth_error(make_mg: Callable[..., MediaGuru]) -> None:
    mg = make_mg(lambda _r: httpx.Response(200))
    mg.store.delete("x")

    async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> None:
        await asyncio.sleep(0)
        raise AssertionError("must not run")

    with pytest.raises(AuthError):
        await mg.acall("x", op)
