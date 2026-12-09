"""Offline tests of the LinkedIn platform (httpx.MockTransport only)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mediaguru import Settings
from mediaguru.errors import AuthError, ConfigError, PlatformError
from mediaguru.markup import format_text
from mediaguru.models import Media, Post, Visibility
from mediaguru.platforms import linkedin as li
from mediaguru.platforms.linkedin import LinkedInPlatform, escape_commentary
from mediaguru.tokens import Token

TOKEN = Token(access_token="tok", extra={"person_urn": "urn:li:person:abc"})
Handler = Callable[[httpx.Request], httpx.Response]


def client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def platform(settings: Settings) -> LinkedInPlatform:
    return LinkedInPlatform(settings)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def nosleep(_: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(li.asyncio, "sleep", nosleep)


def media(tmp_path: Path, name: str, data: bytes = b"data", alt: str | None = None) -> Media:
    p = tmp_path / name
    p.write_bytes(data)
    return Media.from_path(p, alt=alt)


# -- escape_commentary ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain text\nline", "plain text\nline"),
        ("* Point 1", r"\* Point 1"),
        ("a_b ~c~ (x) [y] {z} <w> | @me", r"a\_b \~c\~ \(x\) \[y\] \{z\} \<w\> \| \@me"),
        ("#coding rocks", "#coding rocks"),
        ("C# and # alone", r"C\# and \# alone"),
        ("(#tag)", r"\(#tag\)"),
        (r"back\slash", r"back\\slash"),
        (r"already \* escaped", r"already \\\* escaped"),
        (r"\#tag", r"\\\#tag"),
        (r"a\b", r"a\\b"),
        ("trailing \\", "trailing \\\\"),
    ],
)
def test_escape_commentary(raw: str, expected: str) -> None:
    assert escape_commentary(raw) == expected


def test_escape_is_not_idempotent() -> None:
    """Callers pass raw text: an existing backslash is data, so it is escaped too."""
    once = escape_commentary("a*b")
    assert once == r"a\*b"
    assert escape_commentary(once) == r"a\\\*b"


# -- validate ---------------------------------------------------------------------------------------------


def test_validate_ok_and_empty_and_long(platform: LinkedInPlatform) -> None:
    assert platform.validate(Post("hello")) == []
    assert platform.validate(Post("  "))
    assert any("3000" in p for p in platform.validate(Post("x" * 3001)))
    assert platform.validate(Post("x" * 3000)) == []
    assert any("reply_to" in p for p in platform.validate(Post("x", reply_to="1")))


def test_validate_media_rules(platform: LinkedInPlatform, tmp_path: Path) -> None:
    img = media(tmp_path, "a.png")
    vid = media(tmp_path, "v.mp4")
    assert platform.validate(Post("x", media=(img,))) == []
    assert platform.validate(Post("x", media=(vid,))) == []
    assert any("alone" in p for p in platform.validate(Post("x", media=(vid, img))))
    many = tuple(media(tmp_path, f"i{i}.jpg") for i in range(21))
    assert any("20" in p for p in platform.validate(Post("x", media=many)))
    webp = Media(path=tmp_path / "a.webp", mime="image/webp")
    assert any("JPEG" in p for p in platform.validate(Post("x", media=(webp,))))
    assert any("alt" in p for p in platform.validate(Post("x", media=(media(tmp_path, "b.png", alt="a" * 4087),))))
    assert any("MP4" in p for p in platform.validate(Post("x", media=(media(tmp_path, "q.mov"),))))


def test_validate_video_too_big(platform: LinkedInPlatform, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(li, "MAX_VIDEO_BYTES", 2)
    assert any("larger" in p for p in platform.validate(Post("x", media=(media(tmp_path, "v.mp4"),))))


# -- authorize / exchange / refresh / whoami --------------------------------------------------------------


def test_authorize(platform: LinkedInPlatform) -> None:
    req = platform.authorize()
    u = urlparse(req.url)
    q = parse_qs(u.query)
    assert u.netloc == "www.linkedin.com"
    assert q["client_id"] == ["li-id"]
    assert q["state"] == [req.state]
    assert q["scope"] == ["openid profile w_member_social"]
    assert q["redirect_uri"] == ["http://127.0.0.1:8083/linkedin/auth"]
    assert "%20" in req.url
    assert "li-secret" not in req.url


def test_authorize_needs_credentials(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        LinkedInPlatform(Settings(data_dir=tmp_path, env={})).authorize()


async def test_exchange(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/oauth/v2/accessToken":
            return httpx.Response(200, json={"access_token": "A", "expires_in": 5184000, "scope": "openid"})
        return httpx.Response(200, json={"sub": "782bbtaQ", "name": "Ann"})

    token = await platform.exchange(client(handler), "CODE", "")
    assert token.access_token == "A"
    assert token.extra == {"person_urn": "urn:li:person:782bbtaQ"}
    form = parse_qs(seen[0].content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["client_secret"] == ["li-secret"]
    assert form["code"] == ["CODE"]
    assert seen[0].url.query == b""
    assert seen[1].headers["authorization"] == "Bearer A"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "invalid_request"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["x"]),
        httpx.Response(200, json={"nope": 1}),
    ],
)
async def test_exchange_token_errors(platform: LinkedInPlatform, response: httpx.Response) -> None:
    with pytest.raises(AuthError):
        await platform.exchange(client(lambda _r: response), "c", "")


async def test_exchange_identity_failures(platform: LinkedInPlatform) -> None:
    def no_sub(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("accessToken"):
            return httpx.Response(200, json={"access_token": "A"})
        return httpx.Response(200, json={"name": "x"})

    def forbidden(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("accessToken"):
            return httpx.Response(200, json={"access_token": "A"})
        return httpx.Response(403, json={})

    with pytest.raises(AuthError, match="sub"):
        await platform.exchange(client(no_sub), "c", "")
    with pytest.raises(AuthError, match="identity"):
        await platform.exchange(client(forbidden), "c", "")


async def test_refresh(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"access_token": "B", "expires_in": 100})

    old = Token(access_token="A", refresh_token="R", extra={"person_urn": "urn:li:person:z"})
    new = await platform.refresh(client(handler), old)
    assert new.access_token == "B"
    assert new.refresh_token == "R"  # kept when not rotated
    assert new.extra == {"person_urn": "urn:li:person:z"}
    assert parse_qs(seen[0].content.decode())["refresh_token"] == ["R"]


async def test_refresh_rotates(platform: LinkedInPlatform) -> None:
    resp = httpx.Response(200, json={"access_token": "B", "refresh_token": "R2"})
    new = await platform.refresh(client(lambda _r: resp), Token(access_token="A", refresh_token="R"))
    assert new.refresh_token == "R2"


async def test_refresh_without_token_or_rejected(platform: LinkedInPlatform) -> None:
    with pytest.raises(AuthError, match="auth linkedin"):
        await platform.refresh(client(lambda _r: httpx.Response(500)), Token(access_token="A"))
    with pytest.raises(AuthError):
        await platform.refresh(
            client(lambda _r: httpx.Response(400, json={})), Token(access_token="A", refresh_token="R")
        )


async def test_whoami(platform: LinkedInPlatform) -> None:
    handler: Handler = lambda _r: httpx.Response(200, json={"sub": "s1", "name": "Ann"})  # ruff: ignore[lambda-assignment]
    assert await platform.whoami(client(handler), TOKEN) == {"id": "s1", "name": "Ann"}
    assert await platform.whoami(client(lambda _r: httpx.Response(200, json=[1])), TOKEN) == {"id": "", "name": ""}
    with pytest.raises(PlatformError):
        await platform.whoami(client(lambda _r: httpx.Response(200, text="x")), TOKEN)


# -- publish: text ----------------------------------------------------------------------------------------


def post_handler(seen: list[httpx.Request]) -> Handler:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(201, headers={"x-restli-id": "urn:li:share:99"})

    return handler


async def test_publish_escapes_exactly_once_after_format_text(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []
    text = format_text("a_b (x) \\ #tag", platform="linkedin")
    assert text == r"a_b (x) \ #tag"  # format_text does not escape
    await platform.publish(client(post_handler(seen)), TOKEN, Post(text))
    assert json.loads(seen[0].content)["commentary"] == r"a\_b \(x\) \\ #tag"


async def test_publish_text(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []
    res = await platform.publish(
        client(post_handler(seen)), TOKEN, Post("Hi *there* #tag", visibility=Visibility.CONNECTIONS)
    )
    assert res.ok
    assert res.id == "urn:li:share:99"
    assert res.url == "https://www.linkedin.com/feed/update/urn:li:share:99/"
    (req,) = seen
    assert req.url.path == "/rest/posts"
    assert req.headers["linkedin-version"] == platform.settings.linkedin_version
    assert req.headers["x-restli-protocol-version"] == "2.0.0"
    assert req.headers["authorization"] == "Bearer tok"
    body = json.loads(req.content)
    assert body["author"] == "urn:li:person:abc"
    assert body["commentary"] == r"Hi \*there\* #tag"
    assert body["visibility"] == "CONNECTIONS"
    assert body["lifecycleState"] == "PUBLISHED"
    assert body["distribution"]["feedDistribution"] == "MAIN_FEED"
    assert "content" not in body


async def test_publish_public_by_default(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []
    await platform.publish(client(post_handler(seen)), TOKEN, Post("x"))
    assert json.loads(seen[0].content)["visibility"] == "PUBLIC"


async def test_publish_requires_person_urn_and_id(platform: LinkedInPlatform) -> None:
    with pytest.raises(AuthError, match="URN"):
        await platform.publish(client(post_handler([])), Token(access_token="t"), Post("x"))
    with pytest.raises(PlatformError, match="x-restli-id"):
        await platform.publish(client(lambda _r: httpx.Response(201)), TOKEN, Post("x"))


async def test_publish_post_not_retried_on_5xx(platform: LinkedInPlatform) -> None:
    calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(PlatformError):
        await platform.publish(client(handler), TOKEN, Post("x"))
    assert len(calls) == 1


async def test_delete(platform: LinkedInPlatform) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(204)

    await platform.delete(client(handler), TOKEN, "urn:li:share:99")
    assert seen[0].method == "DELETE"
    assert seen[0].url.raw_path == b"/rest/posts/urn%3Ali%3Ashare%3A99"
    assert seen[0].headers["x-restli-method"] == "DELETE"
    with pytest.raises(PlatformError):
        await platform.delete(client(lambda _r: httpx.Response(404)), TOKEN, "urn:li:share:1")


# -- publish: images --------------------------------------------------------------------------------------


def media_handler(seen: list[httpx.Request]) -> Handler:
    n = {"i": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/rest/images":
            n["i"] += 1
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": f"https://up.example/img{n['i']}", "image": f"urn:li:image:{n['i']}"}},
            )
        if req.method == "PUT":
            return httpx.Response(201)
        return httpx.Response(201, headers={"x-restli-id": "urn:li:share:7"})

    return handler


async def test_publish_single_image(platform: LinkedInPlatform, tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    img = media(tmp_path, "a.png", b"PNGDATA", alt="a cat")
    res = await platform.publish(client(media_handler(seen)), TOKEN, Post("x", media=(img,)))
    assert res.ok
    init, put, create = seen
    assert json.loads(init.content) == {"initializeUploadRequest": {"owner": "urn:li:person:abc"}}
    assert init.url.query == b"action=initializeUpload"
    assert put.method == "PUT"
    assert put.content == b"PNGDATA"
    assert put.headers["authorization"] == "Bearer tok"
    assert json.loads(create.content)["content"] == {"media": {"id": "urn:li:image:1", "altText": "a cat"}}


async def test_publish_single_image_without_alt(platform: LinkedInPlatform, tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    await platform.publish(client(media_handler(seen)), TOKEN, Post("x", media=(media(tmp_path, "a.jpg"),)))
    assert json.loads(seen[-1].content)["content"] == {"media": {"id": "urn:li:image:1"}}


async def test_publish_multi_image(platform: LinkedInPlatform, tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    imgs = (media(tmp_path, "a.png", alt="one"), media(tmp_path, "b.png"))
    await platform.publish(client(media_handler(seen)), TOKEN, Post("x", media=imgs))
    content = json.loads(seen[-1].content)["content"]
    assert content == {"multiImage": {"images": [{"id": "urn:li:image:1", "altText": "one"}, {"id": "urn:li:image:2"}]}}


@pytest.mark.parametrize("value", [{}, {"uploadUrl": "https://u"}, "bad"])
async def test_image_init_bad_response(platform: LinkedInPlatform, tmp_path: Path, value: object) -> None:
    handler: Handler = lambda _r: httpx.Response(200, json={"value": value})  # ruff: ignore[lambda-assignment]
    with pytest.raises(PlatformError):
        await platform.publish(client(handler), TOKEN, Post("x", media=(media(tmp_path, "a.png"),)))


async def test_init_invalid_json(platform: LinkedInPlatform, tmp_path: Path) -> None:
    for resp in (httpx.Response(200, text="nope"), httpx.Response(200, json=[1])):
        with pytest.raises(PlatformError):
            await platform.publish(client(lambda _r, r=resp: r), TOKEN, Post("x", media=(media(tmp_path, "a.png"),)))


# -- publish: video ---------------------------------------------------------------------------------------


def video_handler(seen: list[httpx.Request], statuses: list[dict[str, str]], etag: str | None = '"e1"') -> Handler:
    queue = list(statuses)
    data = b"A" * 10

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/rest/videos" and req.url.params["action"] == "initializeUpload":
            parts = [
                {"uploadUrl": "https://up.example/p1", "firstByte": 0, "lastByte": 3},
                {"uploadUrl": "https://up.example/p2", "firstByte": 4, "lastByte": len(data) - 1},
            ]
            return httpx.Response(
                200, json={"value": {"video": "urn:li:video:V", "uploadInstructions": parts, "uploadToken": "T"}}
            )
        if req.method == "PUT":
            headers = {"etag": etag} if etag else {}
            if etag:
                headers["etag"] = etag if req.url.path.endswith("p1") else '"e2"'
            return httpx.Response(200, headers=headers)
        if req.url.path == "/rest/videos":
            return httpx.Response(200)
        if req.method == "GET":
            return httpx.Response(200, json=queue.pop(0) if len(queue) > 1 else queue[0])
        return httpx.Response(201, headers={"x-restli-id": "urn:li:share:V"})

    return handler


async def test_publish_video(platform: LinkedInPlatform, tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    vid = media(tmp_path, "v.mp4", b"A" * 10)
    handler = video_handler(seen, [{"status": "PROCESSING"}, {"status": "AVAILABLE"}])
    res = await platform.publish(client(handler), TOKEN, Post("x", media=(vid,)))
    assert res.id == "urn:li:share:V"
    init, p1, p2, fin, poll1, poll2, create = seen
    assert json.loads(init.content)["initializeUploadRequest"] == {
        "owner": "urn:li:person:abc",
        "fileSizeBytes": 10,
        "uploadCaptions": False,
        "uploadThumbnail": False,
    }
    assert (p1.content, p2.content) == (b"AAAA", b"AAAAAA")
    assert "authorization" not in p1.headers
    assert p1.headers["content-type"] == "application/octet-stream"
    assert json.loads(fin.content) == {
        "finalizeUploadRequest": {"video": "urn:li:video:V", "uploadToken": "T", "uploadedPartIds": ["e1", "e2"]}
    }
    assert poll1.url.raw_path == b"/rest/videos/urn%3Ali%3Avideo%3AV"
    assert poll2.method == "GET"
    assert json.loads(create.content)["content"] == {"media": {"id": "urn:li:video:V", "title": "v"}}


async def test_video_missing_etag(platform: LinkedInPlatform, tmp_path: Path) -> None:
    vid = media(tmp_path, "v.mp4", b"A" * 10)
    with pytest.raises(PlatformError, match="ETag"):
        await platform.publish(
            client(video_handler([], [{"status": "AVAILABLE"}], etag=None)), TOKEN, Post("x", media=(vid,))
        )


async def test_video_processing_failed_and_timeout(
    platform: LinkedInPlatform, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = media(tmp_path, "v.mp4", b"A" * 10)
    failed = video_handler([], [{"status": "PROCESSING_FAILED", "processingFailureReason": "bad codec"}])
    with pytest.raises(PlatformError, match="bad codec"):
        await platform.publish(client(failed), TOKEN, Post("x", media=(vid,)))
    monkeypatch.setattr(li, "POLL_TIMEOUT", 6.0)
    stuck = video_handler([], [{"status": "PROCESSING"}])
    with pytest.raises(PlatformError, match="PROCESSING"):
        await platform.publish(client(stuck), TOKEN, Post("x", media=(vid,)))


async def test_video_poll_forbidden_is_tolerated_other_errors_not(platform: LinkedInPlatform, tmp_path: Path) -> None:
    vid = media(tmp_path, "v.mp4", b"A" * 10)

    def make(status: int) -> Handler:
        inner = video_handler([], [{"status": "AVAILABLE"}])

        def handler(req: httpx.Request) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(status)
            return inner(req)

        return handler

    res = await platform.publish(client(make(403)), TOKEN, Post("x", media=(vid,)))
    assert res.ok
    with pytest.raises(PlatformError):
        await platform.publish(client(make(404)), TOKEN, Post("x", media=(vid,)))


async def test_video_init_bad_response(platform: LinkedInPlatform, tmp_path: Path) -> None:
    vid = media(tmp_path, "v.mp4")
    handler: Handler = lambda _r: httpx.Response(200, json={"value": {"video": "urn:li:video:V"}})  # ruff: ignore[lambda-assignment]
    with pytest.raises(PlatformError, match="uploadInstructions"):
        await platform.publish(client(handler), TOKEN, Post("x", media=(vid,)))
