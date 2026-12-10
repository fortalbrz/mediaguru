"""MCP server tests (FastMCP in-memory client and the ASGI app)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from starlette.testclient import TestClient

from mediaguru import MediaGuru, Settings
from mediaguru.server.mcp import create_mcp, create_mcp_app
from mediaguru.tokens import TokenStore
from tests.server import FakePlatform, make_fake_mg

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def mg(settings: Settings, authorized: TokenStore) -> MediaGuru:
    return make_fake_mg(settings, authorized)


@pytest.fixture
def png(tmp_path: Path) -> Path:
    path = tmp_path / "pic.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return path


async def call(mg: MediaGuru, tool: str, args: dict[str, Any] | None = None) -> Any:
    async with Client(create_mcp(mg)) as c:
        return (await c.call_tool(tool, args or {})).data


async def test_lists_the_tools(mg: MediaGuru) -> None:
    async with Client(create_mcp(mg)) as c:
        names = {t.name for t in await c.list_tools()}
    assert names == {"publish_post", "delete_post", "status", "history", "preview_post", "draft_post"}


async def test_publish_post_with_image(mg: MediaGuru, png: Path) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "platforms": ["x"], "image_path": str(png), "alt": "pic"})
    assert out["ok"] is True
    x = mg.platform("x")
    assert isinstance(x, FakePlatform)
    assert x.published[0].media[0].alt == "pic"


async def test_publish_post_dry_run(mg: MediaGuru) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "dry_run": True})
    assert [r["dry_run"] for r in out["results"]] == [True, True]


@pytest.mark.parametrize("image", ["https://evil.example/a.png", "no-such-file.png"])
async def test_publish_post_rejects_non_local_image(mg: MediaGuru, image: str) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "image_path": image})
    assert out["ok"] is False
    assert "image_path" in out["error"]


async def test_publish_post_errors_are_results(mg: MediaGuru) -> None:
    assert (await call(mg, "publish_post", {"text": "x" * 99}))["ok"] is False
    assert (await call(mg, "publish_post", {"text": "t", "platforms": ["nope"]}))["ok"] is False


async def test_delete_post(mg: MediaGuru) -> None:
    assert (await call(mg, "delete_post", {"platform": "x", "post_id": "7"}))["ok"] is True
    assert (await call(mg, "delete_post", {"platform": "nope", "post_id": "7"}))["ok"] is False


async def test_status_and_history(mg: MediaGuru) -> None:
    assert (await call(mg, "status"))["x"]["account"] == {"name": "user-x"}
    await call(mg, "publish_post", {"text": "logged", "platforms": ["x"]})
    assert (await call(mg, "history", {"limit": 5}))[0]["text"] == "logged"


async def test_preview_post_sends_nothing(mg: MediaGuru) -> None:
    out = await call(mg, "preview_post", {"text": "**bold** hello"})
    assert set(out["platforms"]) == {"x", "linkedin"}
    assert "**" not in out["platforms"]["x"]["text"]
    long = await call(mg, "preview_post", {"text": "word " * 40, "platforms": ["x"]})
    assert long["ok"] is False
    assert long["platforms"]["x"]["problems"]
    assert (await call(mg, "preview_post", {"text": "t", "platforms": ["nope"]}))["ok"] is False
    x = mg.platform("x")
    assert isinstance(x, FakePlatform)
    assert x.published == []


# ---------------------------------------------------------------------- ASGI app


def test_app_auth_routes_and_health(mg: MediaGuru) -> None:
    with TestClient(create_mcp_app(mg), base_url="http://localhost", follow_redirects=False) as c:
        assert c.get("/health").json()["ok"] is True
        r = c.get("/x/auth")
        assert r.status_code == 302
        assert r.headers["location"].startswith("https://auth.example/x")
        done = c.get("/x/auth", params={"code": "c", "state": "st-x"})
        assert done.status_code == 200
        bad = c.get("/linkedin/auth", params={"error": "denied", "error_description": "<b>x</b>"})
        assert bad.status_code == 400
        assert "<b>" not in bad.text


def test_app_docs_describe_the_tools(settings: Settings, authorized: TokenStore) -> None:
    keyed = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    with TestClient(create_mcp_app(make_fake_mg(keyed, authorized)), base_url="http://localhost") as c:
        assert "swagger-ui" in c.get("/docs").text
        assert "redoc" in c.get("/redoc").text
        spec = c.get("/openapi.json").json()
        assert c.post("/mcp", json={}, headers=HEADERS).status_code == 401
    examples = spec["paths"]["/mcp"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    assert set(examples) == {
        "tools/list",
        "publish_post",
        "delete_post",
        "status",
        "history",
        "preview_post",
        "draft_post",
    }
    assert examples["publish_post"]["value"]["params"]["arguments"]["text"] == "string"
    assert "text" in spec["components"]["schemas"]["publish_post_arguments"]["properties"]
    assert spec["components"]["securitySchemes"]["bearerAuth"]["type"] == "http"


def test_app_streamable_http_round_trip(mg: MediaGuru) -> None:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    with TestClient(create_mcp_app(mg), base_url="http://localhost") as c:
        assert c.post("/mcp", json=init, headers=HEADERS).status_code == 200
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=HEADERS)
    assert {t["name"] for t in r.json()["result"]["tools"]} >= {"publish_post", "status"}


def test_app_api_key_guard(settings: Settings, authorized: TokenStore) -> None:
    s = dataclasses.replace(settings, env={**settings.env, "MEDIAGURU_API_KEY": "k3y"})
    app = create_mcp_app(make_fake_mg(s, authorized))
    with TestClient(app, base_url="http://localhost", follow_redirects=False) as c:
        assert c.post("/mcp", json={}, headers=HEADERS).status_code == 401
        assert c.post("/mcp", json={}, headers={**HEADERS, "Authorization": "Bearer k3y"}).status_code != 401
        assert c.get("/health").status_code == 200
        assert c.get("/x/auth").status_code == 401
        assert c.get("/x/auth", headers={"Authorization": "Bearer k3y"}).status_code == 302
        assert c.get("/x/auth", params={"key": "k3y"}).status_code == 302
        assert c.get("/x/auth", params={"code": "c", "state": "s"}).status_code == 400


def test_app_refuses_foreign_host_and_origin(mg: MediaGuru) -> None:
    with TestClient(create_mcp_app(mg), base_url="http://rebind.example") as c:
        assert c.get("/health").status_code == 403
    with TestClient(create_mcp_app(mg), base_url="http://localhost") as c:
        assert c.post("/mcp", json={}, headers={**HEADERS, "Origin": "http://evil.example"}).status_code == 403
        assert c.get("/health", headers={"Origin": "http://evil.example"}).status_code == 200


async def test_media_dir_confines_image_path(settings: Settings, authorized: TokenStore, tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")
    link = root / "link.png"
    try:
        link.symlink_to(outside)
    except OSError:  # symlinks need privileges on Windows
        link = None
    mg = make_fake_mg(dataclasses.replace(settings, media_dir=root), authorized)
    args = {"text": "hi", "platforms": ["x"]}
    async with Client(create_mcp(mg)) as c:
        assert (await c.call_tool("publish_post", {**args, "image_path": str(root / "ok.png")})).data["ok"] is True
        for bad in (outside, root / ".." / "secret.png", *([link] if link else [])):
            out = (await c.call_tool("publish_post", {**args, "image_path": str(bad)})).data
            assert out["ok"] is False
            assert "media_dir" in out["error"]


async def test_publish_post_markdown_flag(mg: MediaGuru) -> None:
    x = mg.platform("x")
    assert isinstance(x, FakePlatform)
    await call(mg, "publish_post", {"text": "**b** t", "platforms": ["x"]})
    await call(mg, "publish_post", {"text": "**b** t", "platforms": ["x"], "markdown": False})
    assert "**" not in x.published[0].text
    assert x.published[1].text == "**b** t"


def test_create_mcp_builds_client_from_settings(settings: Settings) -> None:
    assert create_mcp(settings=settings).name == "mediaguru"


class FakeChat:
    def __init__(self, text: str) -> None:
        self.text = text

    def set_system_message(self, text: str) -> None:
        pass

    async def achat(self, prompt: str) -> str:
        return self.text


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the LLM with a canned two-post reply; returns the list that records nothing published."""
    reply = "===LINKEDIN===\nLinkedIn post 🚀\n===X===\nX post 🔥\n"
    monkeypatch.setattr("mediaguru.drafting.default_chat", lambda _s: FakeChat(reply))
    return []


async def test_draft_post_ok_and_publishes_nothing(mg: MediaGuru, llm: list[str]) -> None:
    out = await call(mg, "draft_post", {"instruction": "market risk"})
    assert out["ok"] is True
    assert [(p["platform"], p["text"], p["ok"]) for p in out["posts"]] == [
        ("linkedin", "LinkedIn post 🚀", True),
        ("x", "X post 🔥", True),
    ]
    assert fake_published(mg) == 0


def fake_published(mg: MediaGuru) -> int:
    return sum(len(p.published) for p in (mg.platform(n) for n in ("x", "linkedin")) if isinstance(p, FakePlatform))


async def test_draft_post_error_is_a_dict(mg: MediaGuru, llm: list[str]) -> None:
    out = await call(mg, "draft_post", {"instruction": "  "})
    assert out["ok"] is False
    assert "instruction" in out["error"]


async def test_draft_post_returns_image_prompt(
    settings: Settings, authorized: TokenStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = "===LINKEDIN===\nli\n===X===\nx\n===IMAGE===\na lighthouse\n"
    monkeypatch.setattr("mediaguru.drafting.default_chat", lambda _s: FakeChat(reply))
    mg = make_fake_mg(dataclasses.replace(settings, create_image=True), authorized)
    out = await call(mg, "draft_post", {"instruction": "x"})
    assert out["image_prompt"] == "a lighthouse"


@pytest.fixture
def gen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    from mediaguru import images
    from mediaguru.errors import ConfigError

    prompts: list[str] = []

    async def fake(settings: Settings, prompt: str, *, directory: Path | None = None) -> images.GeneratedFile:  # ruff: ignore[unused-async]
        prompts.append(prompt)
        if prompt == "boom":
            raise ConfigError("image generation failed: no provider")
        path = tmp_path / "generated.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        return images.GeneratedFile(path, "gemini", "m1", prompt)

    monkeypatch.setattr(images, "agenerate_image", fake)
    return prompts


async def test_publish_post_with_generated_image(mg: MediaGuru, gen: list[str]) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "platforms": ["x"], "generate_image": "a lighthouse"})
    assert out["ok"] is True
    assert gen == ["a lighthouse"]
    post = mg.platform("x").published[0]  # type: ignore[attr-defined]
    assert post.media[0].alt == "a lighthouse"
    assert out["generated_image"]["model"] == "m1"


async def test_publish_post_generate_and_path_are_exclusive(mg: MediaGuru, png: Path, gen: list[str]) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "image_path": str(png), "generate_image": "p"})
    assert out["ok"] is False
    assert "either" in out["error"]
    assert gen == []


async def test_publish_post_generation_failure_is_a_dict(mg: MediaGuru, gen: list[str]) -> None:
    out = await call(mg, "publish_post", {"text": "hi", "generate_image": "boom"})
    assert out["ok"] is False
    assert "image generation failed" in out["error"]
    assert fake_published(mg) == 0


async def test_draft_post_thread(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "mediaguru.drafting.default_chat",
        lambda _s: FakeChat("===LINKEDIN===\nli\n===X===\nhook\n---\nsecond\n"),
    )
    out = await call(mg, "draft_post", {"instruction": "market risk", "thread": True})
    assert out["posts"][1]["parts"] == ["hook", "second"]
