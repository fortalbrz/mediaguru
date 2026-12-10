"""Live checks of LLM drafting (``mediaguru.drafting``) through the real ``pyllmrouter``.

Nothing is published: these tests only call the LLM, so no X/LinkedIn credentials are needed and no post is created.
They spend a little of whatever LLM access ``pyllmrouter`` finds (a Claude/Gemini/Codex login, an API key, local
Ollama...): one tiny completion to probe the provider plus one per test (about six in all). They **skip** when
``pyllmrouter`` is not installed
(``uv sync --extra llm``) or no provider is usable; set ``[llm] provider`` / ``model`` in ``mediaguru.toml`` (or
``LLMROUTER_PROVIDER``) to choose one. Model output is not deterministic, so the assertions check structure, limits and
the presence of emoji, never exact wording.

Run: ``uv run pytest -m live --no-cov -s tests/live/test_live_llm.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.drafting import Draft, DraftSession, _say, default_chat, ensure_valid
from mediaguru.errors import ConfigError

pytestmark = pytest.mark.live

INSTRUCTION = "create a post about market risk management"
EMOJI = re.compile(r"[\U0001f300-\U0001faff☀-➿]")


@pytest.fixture(scope="module")
def llm_settings(live_settings: Settings) -> Settings:
    """Live settings with two languages; skips the module when no LLM is usable."""
    pytest.importorskip("pyllmrouter", reason='pip install "mediaguru[llm]"')
    settings = dataclasses.replace(live_settings, languages=("pt-BR", "en-US"), x_tier="free", create_image=False)
    try:  # one tiny real call: a provider can be detected yet unusable (e.g. a CLI that is not signed in)
        asyncio.run(_say(default_chat(settings), "Reply with the single word OK."))
    except ConfigError as exc:
        pytest.skip(f"no usable LLM provider: {exc}")
    return settings


def check(drafts: list[Draft], settings: Settings) -> None:
    """Structure, limits and style every draft set must satisfy."""
    assert [(d.platform, d.language) for d in drafts] == [
        ("linkedin", "pt-BR"),
        ("x", "pt-BR"),
        ("linkedin", "en-US"),
        ("x", "en-US"),
    ]
    for d in drafts:
        assert d.text.strip(), d
        assert d.ok, d.problems
        assert d.length <= d.limit
        assert EMOJI.search(d.text), f"no emoji in {d.platform}/{d.language}: {d.text!r}"
    assert {d.limit for d in drafts if d.platform == "x"} == {settings.x_limit}
    by = {(d.platform, d.language): d.text for d in drafts}
    assert by["linkedin", "pt-BR"] != by["linkedin", "en-US"]  # localized, not copied
    assert by["x", "pt-BR"] != by["x", "en-US"]


async def test_live_draft_per_platform_and_language(llm_settings: Settings) -> None:
    drafts = ensure_valid(await DraftSession(llm_settings).adraft(INSTRUCTION))
    check(drafts, llm_settings)


async def test_live_refine_keeps_the_conversation(llm_settings: Settings) -> None:
    session = DraftSession(llm_settings)
    await session.adraft(INSTRUCTION)
    drafts = await session.adraft("make the X posts shorter and funnier")
    check(drafts, llm_settings)


async def test_live_single_language_markers(llm_settings: Settings) -> None:
    settings = dataclasses.replace(llm_settings, languages=())
    drafts = await DraftSession(settings).adraft(INSTRUCTION)
    assert [(d.platform, d.language) for d in drafts] == [("linkedin", None), ("x", None)]
    assert all(d.ok for d in drafts)


def test_live_rest_draft_publishes_nothing(llm_settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from mediaguru.server import api

    client = TestClient(api.create_app(MediaGuru(llm_settings)), base_url="http://localhost")
    res = client.post("/draft", json={"instruction": INSTRUCTION})
    assert res.status_code == 200, res.text
    posts = res.json()["posts"]
    assert len(posts) == 4
    assert all(p["ok"] and p["text"] for p in posts)


async def test_live_mcp_draft_post(llm_settings: Settings) -> None:
    from fastmcp import Client

    from mediaguru.server.mcp import create_mcp

    async with Client(create_mcp(MediaGuru(llm_settings))) as client:
        data: Any = (await client.call_tool("draft_post", {"instruction": INSTRUCTION})).data
    assert data["ok"] is True, data
    assert len(data["posts"]) == 4


async def test_live_generate_image(live_settings: Settings, tmp_path: Path) -> None:
    """A real image from pyllmrouter; skips when no image backend is usable (``pyllmrouter providers --images``)."""
    pytest.importorskip("pyllmrouter", reason='pip install "mediaguru[llm]"')
    from mediaguru import images

    settings = dataclasses.replace(live_settings, data_dir=tmp_path, media_dir=None)
    try:
        got = await images.agenerate_image(settings, "a small red lighthouse on a cliff at dawn, flat illustration")
    except ConfigError as exc:
        pytest.skip(f"no usable image provider: {exc}")
    assert got.path.parent == tmp_path / "images"
    data = got.path.read_bytes()
    assert data[:4] in {b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"RIFF"} or data[:3] == b"\xff\xd8\xff"
    assert got.provider


async def test_live_draft_includes_image_description(llm_settings: Settings) -> None:
    """With ``[llm] image = true`` the LLM also describes the picture; the description is a usable image prompt."""
    settings = dataclasses.replace(llm_settings, create_image=True)
    session = DraftSession(settings)
    drafts = ensure_valid(await session.adraft(INSTRUCTION))
    check(drafts, settings)
    prompt = session.image_prompt
    assert prompt, "the model returned no ===IMAGE=== block"
    assert len(prompt.split()) >= 4, prompt
    assert "===" not in prompt


def test_live_rest_draft_returns_image_prompt(llm_settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from mediaguru.server import api

    settings = dataclasses.replace(llm_settings, create_image=True)
    client = TestClient(api.create_app(MediaGuru(settings)), base_url="http://localhost")
    res = client.post("/draft", json={"instruction": INSTRUCTION})
    assert res.status_code == 200, res.text
    assert res.json().get("image_prompt")
