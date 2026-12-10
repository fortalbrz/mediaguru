"""Text that came from outside (a page, a model, the user) must never be read as Rich markup in the chat."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.link_resume import LinkResumePost

runner = CliRunner()


class NoSession:
    def __init__(self, settings: object) -> None:
        self.settings = settings
        self.image_prompt = None


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DraftSession", NoSession)


@pytest.mark.parametrize("message", ["cannot read application/[/x] content", "[red]x", "a [/] b", "[bold"])
@pytest.mark.parametrize("error", [ValidationError, ConfigError])
def test_a_pipeline_error_with_markup_in_it_is_printed_literally(
    monkeypatch: pytest.MonkeyPatch, message: str, error: type[Exception]
) -> None:
    async def read(self: object, link: str) -> Any:  # ruff: ignore[unused-async]
        raise error(message)

    monkeypatch.setattr(LinkResumePost, "read", read)
    res = runner.invoke(cli.app, ["chat"], input="/resume https://example.com/a\n/help\n/quit\n")
    assert res.exception is None or isinstance(res.exception, SystemExit)
    assert message in res.output.replace("\n", " ")
    assert "/resume" in res.output  # the chat went on: /help still printed


def test_an_unknown_command_with_markup_does_not_crash_the_chat() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/[/x]\n/[bold\n/quit\n")
    assert isinstance(res.exception, SystemExit) or res.exception is None
    assert "unknown command" in res.output
