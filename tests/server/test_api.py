"""REST API tests (FastAPI TestClient, fake platforms)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mediaguru import MediaGuru, Settings
from mediaguru.server import api
from mediaguru.tokens import TokenStore
from tests.server import FakePlatform, make_fake_mg

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture
def mg(settings: Settings, authorized: TokenStore) -> MediaGuru:
    return make_fake_mg(settings, authorized)


@pytest.fixture
def client(mg: MediaGuru) -> TestClient:
    return TestClient(api.create_app(mg), base_url="http://localhost", follow_redirects=False)


def fake(mg: MediaGuru, name: str) -> FakePlatform:
    p = mg.platform(name)
    assert isinstance(p, FakePlatform)
    return p


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["ok"] is True


def test_swagger_redoc_and_openapi(client: TestClient) -> None:
    assert "swagger-ui" in client.get("/docs").text
    assert "redoc" in client.get("/redoc").text
    spec = client.get("/openapi.json").json()
    assert {"/publish", "/draft", "/status", "/history", "/health"} <= spec.keys() | spec["paths"].keys()
    assert "multipart/form-data" in spec["paths"]["/publish"]["post"]["requestBody"]["content"]
    assert "application/json" in spec["paths"]["/draft"]["post"]["requestBody"]["content"]
    assert spec["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert spec["paths"]["/health"]["get"]["security"] == []


def test_docs_open_but_calls_still_need_the_key(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    with TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost") as c:
        assert all(c.get(p).status_code == 200 for p in ("/docs", "/redoc", "/openapi.json"))
        assert c.get("/status").status_code == 401


def test_status_has_no_secrets(client: TestClient) -> None:
    r = client.get("/status")
    assert r.status_code == 200
    assert r.json()["x"]["account"] == {"name": "user-x"}
    assert "x-access" not in r.text
    assert "li-secret" not in r.text


def test_publish_text_all_platforms(client: TestClient, mg: MediaGuru) -> None:
    r = client.post("/publish", data={"text": "hello"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert [x["platform"] for x in r.json()["results"]] == ["x", "linkedin"]
    assert client.get("/history").json()[0]["text"] == "hello"


def test_publish_subset_dry_run(client: TestClient, mg: MediaGuru) -> None:
    r = client.post("/publish", data={"text": "hi", "platforms": "x", "dry_run": "true"})
    assert [x["dry_run"] for x in r.json()["results"]] == [True]
    assert fake(mg, "x").published == []


def test_publish_with_uploads_cleans_temp(client: TestClient, mg: MediaGuru) -> None:
    files = [("image", ("../../evil name.PNG", PNG, "image/png"))]
    r = client.post("/publish", data={"text": "pic", "platforms": "x", "alt": "a cat"}, files=files)
    assert r.status_code == 200
    media = fake(mg, "x").published[0].media[0]
    assert media.alt == "a cat"
    assert media.path.name == "upload0.png"
    assert not media.path.exists()
    assert not media.path.parent.exists()


def test_publish_empty_file_part_ignored(client: TestClient, mg: MediaGuru) -> None:
    r = client.post(
        "/publish", data={"text": "t", "platforms": "x"}, files=[("image", ("", b"", "application/octet-stream"))]
    )
    assert r.status_code == 200
    assert fake(mg, "x").published[0].media == ()


def test_publish_video_field(client: TestClient, mg: MediaGuru) -> None:
    r = client.post(
        "/publish", data={"text": "v", "platforms": "x"}, files=[("video", ("c.mp4", b"0" * 8, "video/mp4"))]
    )
    assert r.status_code == 200
    assert fake(mg, "x").published[0].media[0].is_video


@pytest.mark.parametrize(
    ("data", "status"),
    [
        ({"text": "x" * 200}, 422),  # too long
        ({"text": "t", "platforms": "mastodon"}, 422),
        ({"text": "t", "visibility": "SECRET"}, 422),
        ({}, 422),  # text missing (FastAPI validation)
    ],
)
def test_publish_errors(client: TestClient, data: dict[str, str], status: int) -> None:
    assert client.post("/publish", data=data).status_code == status


def test_publish_unauthorized_platform_is_409(settings: Settings, store: TokenStore) -> None:
    c = TestClient(api.create_app(make_fake_mg(settings, store)), base_url="http://localhost")
    r = c.post("/publish", data={"text": "t"})
    assert r.status_code == 409
    assert "not authorized" in r.json()["detail"]


def test_publish_unsupported_media_is_422(client: TestClient) -> None:
    r = client.post("/publish", data={"text": "t"}, files=[("image", ("a.txt", b"hi", "text/plain"))])
    assert r.status_code == 422


def test_upload_too_large(client: TestClient, mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "MAX_UPLOAD_BYTES", 16)
    r = client.post("/publish", data={"text": "t"}, files=[("image", ("a.png", PNG, "image/png"))])
    assert r.status_code == 413
    assert fake(mg, "x").published == []


def test_request_too_large_by_content_length(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "MAX_FORM_BYTES", 10)
    assert client.post("/publish", data={"text": "x" * 100}).status_code == 413


def test_delete_ok_and_failure(client: TestClient, mg: MediaGuru) -> None:
    assert client.delete("/x/posts/123").json() == {
        "platform": "x",
        "ok": True,
        "id": "123",
        "url": None,
        "error": None,
        "dry_run": False,
    }
    r = client.delete("/linkedin/posts/urn:li:share:9")
    assert r.json()["id"] == "urn:li:share:9"
    assert fake(mg, "linkedin").deleted == ["urn:li:share:9"]
    fake(mg, "x").fail_delete = True
    assert client.delete("/x/posts/1").json()["ok"] is False


def test_delete_bad_platform(client: TestClient) -> None:
    assert client.delete("/mastodon/posts/1").status_code == 422


def test_history_limit_validation(client: TestClient) -> None:
    assert client.get("/history?limit=0").status_code == 422
    assert client.get("/history?limit=5").json() == []


# ---------------------------------------------------------------------- OAuth


def test_auth_redirects(client: TestClient) -> None:
    r = client.get("/x/auth")
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://auth.example/x")
    assert r.headers["cache-control"] == "no-store"


def test_auth_complete(client: TestClient, store: TokenStore) -> None:
    client.get("/linkedin/auth")
    r = client.get("/linkedin/auth", params={"code": "c", "state": "st-linkedin"})
    assert r.status_code == 200
    assert "authorized" in r.text.lower()
    assert "SECRET" not in r.text
    token = store.get("linkedin")
    assert token is not None
    assert token.access_token == "SECRET-ACCESS"


def test_auth_callback_requires_the_initiating_browser_cookie(client: TestClient, store: TokenStore) -> None:
    """Login-CSRF regression: a code/state planted by a third party must not store a token."""
    client.get("/linkedin/auth")  # flow started: pending state exists, cookie jar holds the binding
    attacker = TestClient(client.app, base_url="http://localhost")  # a different browser has no cookie
    r = attacker.get("/linkedin/auth", params={"code": "c", "state": "st-linkedin"})
    assert r.status_code == 400
    assert "not started from this browser" in r.text
    token = store.get("linkedin")
    assert token is None or token.access_token != "SECRET-ACCESS"


def test_auth_failures_are_400_and_escaped(client: TestClient) -> None:
    assert client.get("/mastodon/auth").status_code == 400
    assert client.get("/x/auth", params={"code": "c"}).status_code == 400
    assert client.get("/x/auth", params={"code": "c", "state": "nope"}).status_code == 400
    r = client.get("/x/auth", params={"error": "access_denied", "error_description": "<script>alert(1)</script>"})
    assert r.status_code == 400
    assert "<script>" not in r.text
    assert "&lt;script&gt;" in r.text
    client.get("/x/auth")
    assert client.get("/x/auth", params={"code": "bad", "state": "st-x"}).status_code == 400


def test_auth_missing_credentials_is_400(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, env={})
    c = TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost")
    r = c.get("/x/auth")
    assert r.status_code == 400
    assert "X_CLIENT_ID" in r.text


# ---------------------------------------------------------------------- API key


def test_api_key_guard(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    c = TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost", follow_redirects=False)
    assert c.get("/status").status_code == 401
    assert c.get("/status", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.get("/status", headers={"Authorization": "Basic k3y"}).status_code == 401
    assert c.get("/status", headers={"Authorization": "Bearer k3y"}).status_code == 200
    assert c.post("/publish", data={"text": "t"}).status_code == 401
    assert c.get("/health").status_code == 200
    # OAuth callback stays open (cookie-bound); the start needs the key.
    assert c.get("/x/auth", params={"code": "c", "state": "s"}).status_code == 400
    assert c.get("/x/auth").status_code == 401


def test_oauth_start_requires_key_header_or_query(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    c = TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost", follow_redirects=False)
    assert c.get("/x/auth").status_code == 401
    assert c.get("/x/auth", params={"key": "nope"}).status_code == 401
    assert "?key=" in c.get("/linkedin/auth").json()["detail"]
    assert c.get("/x/auth", headers={"Authorization": "Bearer k3y"}).status_code == 302
    r = c.get("/x/auth", params={"key": "k3y"})
    assert r.status_code == 302
    assert "k3y" not in r.headers["location"]
    assert c.get("/status", params={"key": "k3y"}).status_code == 401  # query key only works for the OAuth start


# ---------------------------------------------------------------------- Host / Origin


def test_foreign_host_is_refused(mg: MediaGuru) -> None:
    c = TestClient(api.create_app(mg), base_url="http://rebind.example", follow_redirects=False)
    assert c.get("/status").status_code == 403
    assert c.get("/health").status_code == 403


@pytest.mark.parametrize("host", ["localhost:8083", "127.0.0.1", "[::1]:9"])
def test_loopback_hosts_are_allowed(mg: MediaGuru, host: str) -> None:
    c = TestClient(api.create_app(mg), base_url=f"http://{host}")
    assert c.get("/status").status_code == 200


def test_public_url_and_bind_host_are_allowed(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, public_url="https://media.example.org", host="10.1.2.3")
    app = api.create_app(make_fake_mg(s, authorized))
    for host in ("media.example.org", "10.1.2.3:8083"):
        assert TestClient(app, base_url=f"http://{host}").get("/status").status_code == 200


def test_cross_origin_post_is_refused(client: TestClient, mg: MediaGuru) -> None:
    r = client.post("/publish", data={"text": "t", "platforms": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert fake(mg, "x").published == []
    assert client.post("/publish", data={"text": "t", "platforms": "x"}, headers={"Origin": "null"}).status_code == 403
    same = client.post("/publish", data={"text": "t", "platforms": "x"}, headers={"Origin": "http://localhost"})
    assert same.status_code == 200


def test_health_is_exempt_from_origin_check(client: TestClient) -> None:
    assert client.get("/health", headers={"Origin": "http://evil.example"}).status_code == 200


# ---------------------------------------------------------------------- preview / markdown


def test_publish_markdown_default_and_plain(client: TestClient, mg: MediaGuru) -> None:
    client.post("/publish", data={"text": "**bold** hi", "platforms": "x"})
    assert "**" not in fake(mg, "x").published[0].text
    client.post("/publish", data={"text": "**bold** hi", "platforms": "x", "markdown": "false"})
    assert fake(mg, "x").published[1].text == "**bold** hi"


def test_create_app_builds_client_from_settings(settings: Settings) -> None:
    app = api.create_app(settings=settings)
    assert TestClient(app, base_url="http://localhost").get("/health").status_code == 200


def test_files_are_not_left_behind(client: TestClient, tmp_path: Path) -> None:
    import tempfile

    before = set(Path(tempfile.gettempdir()).glob("mediaguru-*"))
    client.post("/publish", data={"text": "x" * 200}, files=[("image", ("a.png", PNG, "image/png"))])
    assert set(Path(tempfile.gettempdir()).glob("mediaguru-*")) == before


def test_preview_x_length_is_weighted(mg: MediaGuru) -> None:
    from mediaguru.server import routes

    out: Any = routes.preview(mg, "https://example.com/a/very/long/link/path/that/is/long", "x,linkedin")
    assert out["platforms"]["x"]["length"] == 23  # t.co weighting
    assert out["platforms"]["linkedin"]["length"] > 23


class FakeChat:
    def __init__(self, text: str) -> None:
        self.text = text

    def set_system_message(self, text: str) -> None:
        pass

    async def achat(self, prompt: str) -> str:
        return self.text


def use_llm(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("mediaguru.drafting.default_chat", lambda _s: FakeChat(text))


GOOD = "===LINKEDIN===\nLinkedIn post 🚀\n===X===\nX post 🔥\n"


def test_api_draft_returns_posts_and_publishes_nothing(
    client: TestClient, mg: MediaGuru, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_llm(monkeypatch, GOOD)
    res = client.post("/draft", json={"instruction": "market risk"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert [p["platform"] for p in body["posts"]] == ["linkedin", "x"]
    assert body["posts"][1]["limit"] == 280
    assert fake(mg, "x").published == []
    assert fake(mg, "linkedin").published == []


def test_api_draft_over_limit_is_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    use_llm(monkeypatch, "===LINKEDIN===\nok\n===X===\n" + "a" * 400 + "\n")
    res = client.post("/draft", json={"instruction": "x"})
    assert res.status_code == 422
    assert "x:" in res.json()["detail"]


@pytest.mark.parametrize("body", [{}, {"instruction": 3}, {"instruction": "  "}, [1]])
def test_api_draft_bad_body_is_422(client: TestClient, body: object) -> None:
    assert client.post("/draft", json=body).status_code == 422


def test_api_draft_requires_api_key(
    settings: Settings, authorized: TokenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    use_llm(monkeypatch, GOOD)
    c = TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost")
    assert c.post("/draft", json={"instruction": "x"}).status_code == 401
    assert c.post("/draft", json={"instruction": "x"}, headers={"Authorization": "Bearer k3y"}).status_code == 200


def test_api_draft_returns_image_prompt_when_enabled(
    settings: Settings, authorized: TokenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_llm(monkeypatch, GOOD + "===IMAGE===\na lighthouse at dawn\n")
    s = dataclasses.replace(settings, create_image=True)
    c = TestClient(api.create_app(make_fake_mg(s, authorized)), base_url="http://localhost")
    assert c.post("/draft", json={"instruction": "x"}).json()["image_prompt"] == "a lighthouse at dawn"


def test_api_draft_has_no_image_prompt_by_default(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    use_llm(monkeypatch, GOOD)
    assert "image_prompt" not in client.post("/draft", json={"instruction": "x"}).json()


# -- generated image -------------------------------------------------------------------------------------------


@pytest.fixture
def gen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Replace image generation with a stub that writes a tiny PNG; returns the prompts it received."""
    from mediaguru import images
    from mediaguru.errors import ConfigError

    prompts: list[str] = []

    async def fake(settings: Settings, prompt: str, *, directory: Path | None = None) -> images.GeneratedFile:  # ruff: ignore[unused-async]
        prompts.append(prompt)
        if prompt == "boom":
            raise ConfigError("image generation failed: no provider")
        path = tmp_path / "generated.png"
        path.write_bytes(PNG)
        return images.GeneratedFile(path, "gemini", "m1", prompt)

    monkeypatch.setattr(images, "agenerate_image", fake)
    return prompts


def test_publish_generates_and_attaches_image(client: TestClient, mg: MediaGuru, gen: list[str]) -> None:
    res = client.post("/publish", data={"text": "hi", "platforms": "x", "generate_image": "a lighthouse at dawn"})
    assert res.status_code == 200, res.text
    assert gen == ["a lighthouse at dawn"]
    post = fake(mg, "x").published[0]
    assert [m.path.name for m in post.media] == ["generated.png"]
    assert post.media[0].alt == "a lighthouse at dawn"
    assert res.json()["generated_image"]["provider"] == "gemini"


def test_publish_generated_image_keeps_explicit_alt(client: TestClient, mg: MediaGuru, gen: list[str]) -> None:
    client.post("/publish", data={"text": "hi", "platforms": "x", "generate_image": "p", "alt": "my alt"})
    assert fake(mg, "x").published[0].media[0].alt == "my alt"


def test_publish_generate_image_and_upload_are_exclusive(client: TestClient, mg: MediaGuru, gen: list[str]) -> None:
    res = client.post(
        "/publish",
        data={"text": "hi", "platforms": "x", "generate_image": "p"},
        files={"image": ("a.png", PNG, "image/png")},
    )
    assert res.status_code == 422
    assert gen == []
    assert fake(mg, "x").published == []


def test_publish_generation_failure_publishes_nothing(client: TestClient, mg: MediaGuru, gen: list[str]) -> None:
    res = client.post("/publish", data={"text": "hi", "platforms": "x,linkedin", "generate_image": "boom"})
    assert res.status_code == 400
    assert "image generation failed" in res.json()["detail"]
    assert fake(mg, "x").published == []
    assert fake(mg, "linkedin").published == []


def test_publish_dry_run_does_not_generate(client: TestClient, gen: list[str]) -> None:
    res = client.post("/publish", data={"text": "hi", "platforms": "x", "generate_image": "p", "dry_run": "true"})
    assert res.status_code == 200
    assert gen == []
    assert "generated_image" not in res.json()


def test_api_draft_thread_returns_tweets(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    use_llm(monkeypatch, "===LINKEDIN===\nli\n===X===\nhook\n---\nsecond\n")
    res = client.post("/draft", json={"instruction": "market risk", "thread": True})
    assert res.status_code == 200
    assert res.json()["posts"][1]["parts"] == ["hook", "second"]


def test_api_draft_thread_must_be_boolean(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    use_llm(monkeypatch, GOOD)
    assert client.post("/draft", json={"instruction": "x", "thread": "yes"}).status_code == 422
