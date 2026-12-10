"""Tests for ``mediaguru.images`` (a fake ``pyllmrouter``; nothing is generated)."""

from __future__ import annotations

import dataclasses
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from mediaguru import images
from mediaguru.config import Settings
from mediaguru.errors import ConfigError, ValidationError


class LLMError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class FakeGenerated:
    data: bytes = b"\x89PNG\r\n\x1a\nfake"
    mime: str = "image/png"
    provider: str = "gemini"
    model: str = "m1"

    @property
    def suffix(self) -> str:
        return ".png"

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.data)
        return target


@pytest.fixture
def fake_router(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"error": None}

    async def agenerate_image(prompt: str, provider: str | None = None, model: str | None = None) -> FakeGenerated:  # ruff: ignore[unused-async]
        seen.update(prompt=prompt, provider=provider, model=model)
        if seen["error"]:
            raise seen["error"]
        return FakeGenerated()

    module = types.ModuleType("pyllmrouter")
    module.agenerate_image = agenerate_image  # type: ignore[attr-defined]
    module.LLMError = LLMError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyllmrouter", module)
    return seen


async def test_generates_under_data_dir_images(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    settings = Settings(env={}, data_dir=tmp_path)
    got = await images.agenerate_image(settings, "a lighthouse at dawn")
    assert got.path.parent == tmp_path / "images"
    assert got.path.name.startswith("image-")
    assert got.path.suffix == ".png"
    assert got.path.read_bytes().startswith(b"\x89PNG")
    assert (got.provider, got.model, got.prompt) == ("gemini", "m1", "a lighthouse at dawn")
    assert (fake_router["provider"], fake_router["model"]) == (None, None)  # pyllmrouter's env decides


async def test_uses_media_dir_when_set(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    settings = Settings(env={}, data_dir=tmp_path / "d", media_dir=tmp_path / "media")
    got = await images.agenerate_image(settings, "x")
    assert got.path.parent == tmp_path / "media"


async def test_explicit_directory_wins(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    got = await images.agenerate_image(Settings(env={}, data_dir=tmp_path), "x", directory=tmp_path / "out")
    assert got.path.parent == tmp_path / "out"


async def test_forwards_configured_provider_and_model(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    settings = Settings(env={}, data_dir=tmp_path, image_provider="openai", image_model="gpt-image")
    await images.agenerate_image(settings, "x")
    assert (fake_router["provider"], fake_router["model"]) == ("openai", "gpt-image")


async def test_llm_error_becomes_config_error(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    fake_router["error"] = LLMError("no image provider is usable")
    with pytest.raises(ConfigError, match="no image provider is usable"):
        await images.agenerate_image(Settings(env={}, data_dir=tmp_path), "x")


@pytest.mark.parametrize("prompt", ["", "   "])
async def test_blank_prompt_is_rejected_before_any_call(
    tmp_path: Path, fake_router: dict[str, Any], prompt: str
) -> None:
    with pytest.raises(ValidationError, match="prompt"):
        await images.agenerate_image(Settings(env={}, data_dir=tmp_path), prompt)
    assert "prompt" not in fake_router


async def test_missing_package_names_the_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pyllmrouter", None)
    with pytest.raises(ConfigError, match=r"mediaguru\[llm\]"):
        await images.agenerate_image(Settings(env={}, data_dir=tmp_path), "x")


def test_sync_wrapper(tmp_path: Path, fake_router: dict[str, Any]) -> None:
    got = images.generate_image(Settings(env={}, data_dir=tmp_path), "x")
    assert got.path.is_file()


def test_alt_for_truncates_long_prompts() -> None:
    assert images.alt_for("  short  ") == "short"
    long = images.alt_for("word " * 200)
    assert len(long) <= images.MAX_ALT
    assert long.endswith("…")
