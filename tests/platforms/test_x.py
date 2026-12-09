"""Offline tests of the X platform (httpx.MockTransport only)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mediaguru.config import Settings
from mediaguru.errors import AuthError, ConfigError, PlatformError
from mediaguru.models import Media, Post
from mediaguru.platforms import x as xmod
from mediaguru.platforms.x import XPlatform, x_weighted_length
from mediaguru.tokens import Token

TOKEN = Token(access_token="tok", refresh_token="ref", scope="a b", extra={"k": "v"})


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    """Async client answering from ``handler``."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def media_file(tmp_path: Path, name: str, size: int = 10) -> Media:
    """Create a media file of ``size`` bytes and return the ``Media``."""
    p = tmp_path / name
    p.write_bytes(b"x" * size)
    return Media.from_path(p)


@pytest.fixture
def px(settings: Settings) -> XPlatform:
    """The platform under test."""
    return XPlatform(settings)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record sleeps instead of waiting."""
    slept: list[float] = []

    async def fake(seconds: float) -> None:
        await asyncio.sleep(0)
        slept.append(seconds)

    monkeypatch.setattr(xmod, "_sleep", fake)
    return slept


# -- weighted length -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("Hello, world! 👋", 16),
        ("日本語", 6),
        ("see https://example.com/a/very/long/path?x=1 now", 4 + 23 + 4),
        ("end https://example.com.", 4 + 23 + 1),
        ("a http://x.co b https://y.co", 2 + 23 + 3 + 23),
        ("👨‍👩‍👧", 2),  # ZWJ family
        ("👍🏽", 2),  # skin tone
        ("❤️", 2),  # variation selector
        ("e" + chr(0x301), 1),  # NFC folds to one char
        ("a" + chr(0x2009) + "b", 3),  # thin space is in the light range
        # scheme-less domains count 23 like twitter-text (known TLDs only)
        ("see example.com now", 4 + 23 + 4),
        ("example.com/a/long/path?x=1", 23),
        ("www.example.co.uk, ok", 23 + 4),
        ("end.example.com.", 23 + 1),
        ("mail me@example.com", 8 + 11),  # an e-mail address is not a link
        ("file.py and Node.js", 19),  # not TLDs we know
        ("done.It was", 11),  # ambiguous word-like TLDs are deliberately not matched
        ("example.community", 17),  # TLD must end at a boundary
        # flags and keycaps are one emoji
        ("🇧🇷", 2),
        ("🇧🇷🇺🇸", 4),
        ("1️⃣", 2),
        ("#⃣", 2),
        # ZWJ is free only between pictographs
        ("a‍b", 3),
        ("a‍😀", 1 + 1 + 2),
        ("😀‍a", 2 + 1 + 1),
        ("👨‍👩‍👧‍👦", 2),
        ("👨🏽‍💻", 2),  # man technologist, skin tone
    ],
)
def test_weighted_length(text: str, expected: int) -> None:
    assert x_weighted_length(text) == expected


# -- validate ------------------------------------------------------------------------------------------------


def test_validate_ok(px: XPlatform, tmp_path: Path) -> None:
    assert px.validate(Post("hi", media=(media_file(tmp_path, "a.png"),))) == []


def test_validate_text_rules(px: XPlatform) -> None:
    assert any("no text" in p for p in px.validate(Post("  ")))
    assert any("weighted" in p for p in px.validate(Post("a" * 281)))
    assert px.validate(Post("a" * 280)) == []
    assert any("numeric" in p for p in px.validate(Post("a", reply_to="abc")))
    assert px.validate(Post("a", reply_to="123")) == []


def test_validate_premium_allows_long_post(settings: Settings) -> None:
    import dataclasses

    long = Post("a" * 1000)
    assert any("weighted" in p for p in XPlatform(settings).validate(long))
    premium = dataclasses.replace(settings, x_tier="premium")
    assert XPlatform(premium).validate(long) == []
    assert any("25000" in p for p in XPlatform(premium).validate(Post("a" * 25001)))


def test_validate_media_counts(px: XPlatform, tmp_path: Path) -> None:
    imgs = tuple(media_file(tmp_path, f"{i}.png") for i in range(5))
    assert any("at most 4" in p for p in px.validate(Post("a", media=imgs)))
    assert px.validate(Post("a", media=imgs[:4])) == []
    gif, vid = media_file(tmp_path, "a.gif"), media_file(tmp_path, "a.mp4")
    assert any("one GIF" in p for p in px.validate(Post("a", media=(gif, gif))))
    assert any("one video" in p for p in px.validate(Post("a", media=(vid, vid))))
    assert any("mix" in p for p in px.validate(Post("a", media=(vid, imgs[0]))))
    assert any("mix" in p for p in px.validate(Post("a", media=(gif, imgs[0]))))


def test_validate_media_sizes(px: XPlatform, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert any("empty" in p for p in px.validate(Post("a", media=(media_file(tmp_path, "e.png", 0),))))
    big = media_file(tmp_path, "b.png")
    monkeypatch.setattr(xmod, "MAX_IMAGE_BYTES", 5)
    assert any("allows at most" in p for p in px.validate(Post("a", media=(big,))))
    alt = Media(path=big.path, mime="image/png", alt="x" * 1001)
    monkeypatch.setattr(xmod, "MAX_IMAGE_BYTES", 5 * 1024 * 1024)
    assert any("alt text" in p for p in px.validate(Post("a", media=(alt,))))
    gone = Media(path=tmp_path / "missing.png", mime="image/png")
    assert any("cannot read" in p for p in px.validate(Post("a", media=(gone,))))


# -- OAuth ---------------------------------------------------------------------------------------------------


def test_authorize(px: XPlatform) -> None:
    req = px.authorize()
    u = urlparse(req.url)
    q = parse_qs(u.query)
    assert f"{u.scheme}://{u.netloc}{u.path}" == "https://x.com/i/oauth2/authorize"
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["x-id"]
    assert q["redirect_uri"] == ["http://127.0.0.1:8083/x/auth"]
    assert q["scope"] == [" ".join(px.settings.x_scopes)]
    assert "+" not in req.url.split("scope=")[1].split("&")[0]
    assert q["state"] == [req.state]
    assert q["code_challenge_method"] == ["S256"]
    assert req.verifier
    assert "x-secret" not in req.url


def test_authorize_needs_credentials(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        XPlatform(Settings(data_dir=tmp_path, env={})).authorize()


async def test_exchange(px: XPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "expires_in": 100, "scope": "s"})

    async with client(handler) as http:
        tok = await px.exchange(http, "CODE", "VER")
    req = seen[0]
    assert str(req.url) == "https://api.x.com/2/oauth2/token"
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"x-id:x-secret").decode()
    assert req.headers["content-type"] == "application/x-www-form-urlencoded"
    form = parse_qs(req.content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["CODE"]
    assert form["code_verifier"] == ["VER"]
    assert form["redirect_uri"] == ["http://127.0.0.1:8083/x/auth"]
    assert (tok.access_token, tok.refresh_token, tok.scope) == ("A", "R", "s")
    assert tok.expires_at is not None


async def test_exchange_defaults_when_fields_missing(px: XPlatform) -> None:
    async with client(lambda _: httpx.Response(200, json={"access_token": "A"})) as http:
        tok = await px.exchange(http, "c", "v")
    assert tok.expires_at is not None
    assert tok.refresh_token is None
    assert tok.scope == " ".join(px.settings.x_scopes)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"nope": 1}),
        httpx.Response(200, json=["list"]),
        httpx.Response(200, json={"access_token": "A", "expires_in": "soon"}),
    ],
)
async def test_exchange_failures(px: XPlatform, response: httpx.Response) -> None:
    async with client(lambda _: response) as http:
        with pytest.raises(AuthError):
            await px.exchange(http, "c", "v")


async def test_exchange_network_error(px: XPlatform) -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with client(boom) as http:
        with pytest.raises(AuthError, match="network error"):
            await px.exchange(http, "c", "v")


async def test_refresh_rotates_and_keeps_extra(px: XPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"access_token": "A2", "refresh_token": "R2", "expires_in": 7200})

    async with client(handler) as http:
        tok = await px.refresh(http, TOKEN)
    form = parse_qs(seen[0].content.decode())
    assert form == {"grant_type": ["refresh_token"], "refresh_token": ["ref"]}
    assert (tok.access_token, tok.refresh_token, tok.scope, tok.extra) == ("A2", "R2", "a b", {"k": "v"})


async def test_refresh_keeps_old_refresh_token_when_not_rotated(px: XPlatform) -> None:
    async with client(lambda _: httpx.Response(200, json={"access_token": "A2", "scope": "z"})) as http:
        tok = await px.refresh(http, TOKEN)
    assert (tok.refresh_token, tok.scope) == ("ref", "z")


async def test_refresh_errors(px: XPlatform) -> None:
    async with client(lambda _: httpx.Response(400, json={})) as http:
        with pytest.raises(AuthError, match="no refresh token"):
            await px.refresh(http, Token(access_token="t"))
        with pytest.raises(AuthError, match="HTTP 400"):
            await px.refresh(http, TOKEN)


async def test_refresh_old_without_scope(px: XPlatform) -> None:
    async with client(lambda _: httpx.Response(200, json={"access_token": "A"})) as http:
        tok = await px.refresh(http, Token(access_token="t", refresh_token="r"))
    assert not tok.scope


# -- whoami / delete -----------------------------------------------------------------------------------------


async def test_whoami(px: XPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"data": {"id": "1", "name": "N", "username": "u"}})

    async with client(handler) as http:
        out = await px.whoami(http, TOKEN)
    assert out == {"id": "1", "name": "N", "username": "u"}
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/2/users/me"
    assert seen[0].headers["authorization"] == "Bearer tok"


@pytest.mark.parametrize("body", [{"x": 1}, {"data": [1]}, "text"])
async def test_whoami_bad_body(px: XPlatform, body: object) -> None:
    resp = httpx.Response(200, text=body) if isinstance(body, str) else httpx.Response(200, json=body)
    async with client(lambda _: resp) as http:
        with pytest.raises(PlatformError, match="unexpected"):
            await px.whoami(http, TOKEN)


async def test_delete(px: XPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"data": {"deleted": True}})

    async with client(handler) as http:
        await px.delete(http, TOKEN, "123")
    assert (seen[0].method, seen[0].url.path) == ("DELETE", "/2/tweets/123")


async def test_delete_errors(px: XPlatform) -> None:
    async with client(lambda _: httpx.Response(200, json={"data": {"deleted": False}})) as http:
        with pytest.raises(PlatformError, match="did not confirm"):
            await px.delete(http, TOKEN, "123")
        with pytest.raises(PlatformError, match="invalid tweet id"):
            await px.delete(http, TOKEN, "12/../3")
    async with client(lambda _: httpx.Response(404, json={})) as http:
        with pytest.raises(PlatformError) as ei:
            await px.delete(http, TOKEN, "123")
    assert ei.value.status == 404


# -- publish -------------------------------------------------------------------------------------------------


async def test_publish_text_and_reply(px: XPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(201, json={"data": {"id": "99", "text": "t"}})

    async with client(handler) as http:
        res = await px.publish(http, TOKEN, Post("é", reply_to="55"))
    assert (res.ok, res.id, res.url, res.platform) == (True, "99", "https://x.com/i/status/99", "x")
    assert len(seen) == 1
    assert json.loads(seen[0].content) == {"text": "é", "reply": {"in_reply_to_tweet_id": "55"}}
    assert seen[0].headers["authorization"] == "Bearer tok"


async def test_publish_errors(px: XPlatform) -> None:
    cases = [
        (httpx.Response(402, json={"title": "CreditsDepleted"}), "credits"),
        (
            httpx.Response(403, json={"detail": "You are not allowed to create a Tweet with duplicate content."}),
            "duplicate",
        ),
        (httpx.Response(403, json={"detail": "nope"}), "HTTP 403"),
        (httpx.Response(201, json={"data": {"text": "no id"}}), "no id"),
    ]
    for resp, needle in cases:
        async with client(lambda _, resp=resp: resp) as http:
            with pytest.raises(PlatformError, match=needle):
                await px.publish(http, TOKEN, Post("hi"))


def media_handler(
    log: list[httpx.Request],
    *,
    processing: list[dict] | None = None,
    media_id: str = "777",
    finalize: dict | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Mock of the whole upload flow; ``processing`` are successive STATUS ``processing_info`` values."""
    states = list(processing or [])

    def handler(req: httpx.Request) -> httpx.Response:
        log.append(req)
        path = req.url.path
        if path == "/2/media/upload/initialize":
            return httpx.Response(200, json={"data": {"id": media_id}})
        if path.endswith("/append"):
            return httpx.Response(200, json={"data": {"expires_at": 1}})
        if path.endswith("/finalize"):
            return httpx.Response(200, json={"data": {"id": media_id, **(finalize or {})}})
        if path == "/2/media/upload" and req.method == "GET":
            info = states.pop(0) if states else {"state": "succeeded"}
            return httpx.Response(200, json={"data": {"id": media_id, "processing_info": info}})
        if path == "/2/media/metadata":
            return httpx.Response(200, json={"data": {"id": media_id}})
        return httpx.Response(201, json={"data": {"id": "99", "text": "t"}})

    return handler


async def test_publish_image_with_alt(px: XPlatform, tmp_path: Path) -> None:
    log: list[httpx.Request] = []
    m = Media(path=media_file(tmp_path, "a.png", 6).path, mime="image/png", alt="a cat")
    async with client(media_handler(log)) as http:
        res = await px.publish(http, TOKEN, Post("pic", media=(m,)))
    assert res.id == "99"
    assert [(r.method, r.url.path) for r in log] == [
        ("POST", "/2/media/upload/initialize"),
        ("POST", "/2/media/upload/777/append"),
        ("POST", "/2/media/upload/777/finalize"),
        ("POST", "/2/media/metadata"),
        ("POST", "/2/tweets"),
    ]
    assert json.loads(log[0].content) == {"media_type": "image/png", "total_bytes": 6, "media_category": "tweet_image"}
    assert json.loads(log[3].content) == {"id": "777", "metadata": {"alt_text": {"text": "a cat"}}}
    assert json.loads(log[4].content) == {"text": "pic", "media": {"media_ids": ["777"]}}
    assert all(r.headers["authorization"] == "Bearer tok" for r in log)
    body = log[1].content
    assert b'name="segment_index"' in body
    assert b'name="media"' in body
    assert b"xxxxxx" in body
    assert "multipart/form-data" in log[1].headers["content-type"]


async def test_publish_chunks(px: XPlatform, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xmod, "CHUNK_BYTES", 4)
    log: list[httpx.Request] = []
    m = media_file(tmp_path, "a.gif", 9)  # 3 chunks of 4,4,1
    async with client(media_handler(log)) as http:
        await px.publish(http, TOKEN, Post("", media=(m,)))
    appends = [r for r in log if r.url.path.endswith("/append")]
    assert len(appends) == 3
    for i, r in enumerate(appends):
        assert f'name="segment_index"\r\n\r\n{i}\r\n'.encode() in r.content
    assert json.loads(log[0].content)["media_category"] == "tweet_gif"
    assert json.loads(log[-1].content) == {"media": {"media_ids": ["777"]}}  # empty text omitted
    assert not any(r.url.path == "/2/media/metadata" for r in log)  # no alt


async def test_publish_two_images_in_order(px: XPlatform, tmp_path: Path) -> None:
    log: list[httpx.Request] = []
    ids = iter(["1", "2"])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/initialize"):
            log.append(req)
            return httpx.Response(200, json={"data": {"id": next(ids)}})
        if req.url.path == "/2/tweets":
            log.append(req)
            return httpx.Response(201, json={"data": {"id": "9"}})
        return httpx.Response(200, json={"data": {"id": "x"}})

    ms = (media_file(tmp_path, "a.png"), media_file(tmp_path, "b.jpg"))
    async with client(handler) as http:
        await px.publish(http, TOKEN, Post("t", media=ms))
    assert json.loads(log[-1].content)["media"]["media_ids"] == ["1", "2"]


async def test_publish_video_polls(px: XPlatform, tmp_path: Path, no_sleep: list[float]) -> None:
    log: list[httpx.Request] = []
    handler = media_handler(
        log,
        finalize={"processing_info": {"state": "pending", "check_after_secs": 3}},
        processing=[{"state": "in_progress", "check_after_secs": "bad"}, {"state": "succeeded"}],
    )
    m = Media(path=media_file(tmp_path, "v.mp4").path, mime="video/mp4", alt="ignored")
    async with client(handler) as http:
        res = await px.publish(http, TOKEN, Post("vid", media=(m,)))
    assert res.ok
    assert no_sleep == [3.0, 1.0]
    polls = [r for r in log if r.method == "GET"]
    assert len(polls) == 2
    assert dict(polls[0].url.params) == {"command": "STATUS", "media_id": "777"}
    assert json.loads(log[0].content)["media_category"] == "tweet_video"
    assert not any(r.url.path == "/2/media/metadata" for r in log)  # alt not sent for video


async def test_publish_video_failed(px: XPlatform, tmp_path: Path) -> None:
    log: list[httpx.Request] = []
    handler = media_handler(log, finalize={"processing_info": {"state": "failed"}})
    m = media_file(tmp_path, "v.mp4")
    async with client(handler) as http:
        with pytest.raises(PlatformError, match="processing failed"):
            await px.publish(http, TOKEN, Post("vid", media=(m,)))
    assert not any(r.url.path == "/2/tweets" for r in log)


async def test_publish_video_failed_after_poll(px: XPlatform, tmp_path: Path) -> None:
    handler = media_handler([], finalize={"processing_info": {"state": "pending"}}, processing=[{"state": "failed"}])
    async with client(handler) as http:
        with pytest.raises(PlatformError, match="processing failed"):
            await px.publish(http, TOKEN, Post("v", media=(media_file(tmp_path, "v.mp4"),)))


async def test_publish_video_timeout(px: XPlatform, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xmod, "MAX_PROCESSING_WAIT", 5.0)
    handler = media_handler(
        [],
        finalize={"processing_info": {"state": "pending", "check_after_secs": 2}},
        processing=[{"state": "in_progress", "check_after_secs": 2}] * 10,
    )
    async with client(handler) as http:
        with pytest.raises(PlatformError, match="did not finish"):
            await px.publish(http, TOKEN, Post("v", media=(media_file(tmp_path, "v.mp4"),)))


async def test_upload_init_without_id(px: XPlatform, tmp_path: Path) -> None:
    async with client(lambda _: httpx.Response(200, json={"data": {}})) as http:
        with pytest.raises(PlatformError, match="no id"):
            await px.publish(http, TOKEN, Post("a", media=(media_file(tmp_path, "a.png"),)))


async def test_finalize_is_not_retried(settings: Settings, tmp_path: Path) -> None:
    px = XPlatform(Settings(data_dir=tmp_path, max_retries=2, env=dict(settings.env)))
    calls = {"finalize": 0, "tweets": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/initialize"):
            return httpx.Response(200, json={"data": {"id": "5"}})
        if req.url.path.endswith("/append"):
            return httpx.Response(200, json={"data": {}})
        calls["finalize"] += 1
        return httpx.Response(503, json={})

    async with client(handler) as http:
        with pytest.raises(PlatformError):
            await px.publish(http, TOKEN, Post("a", media=(media_file(tmp_path, "a.png"),)))
    assert calls["finalize"] == 1


@pytest.mark.parametrize("failing_path", ["/2/media/upload/initialize", "/2/media/metadata"])
async def test_credits_depleted_is_friendly_on_media_calls_too(
    px: XPlatform, tmp_path: Path, failing_path: str
) -> None:
    """Regression (live run): a 402 on a media call used to surface as a raw JSON body, only /2/tweets was mapped."""
    log: list[httpx.Request] = []
    ok = media_handler(log)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == failing_path:
            return httpx.Response(402, json={"detail": "credits depleted", "status": 402})
        return ok(req)

    m = Media(path=media_file(tmp_path, "a.png", 6).path, mime="image/png", alt="a cat")
    async with client(handler) as http:
        with pytest.raises(PlatformError, match="credits are depleted") as info:
            await px.publish(http, TOKEN, Post("hi", media=(m,)))
    assert info.value.status == 402
