"""``mediaguru post --fit``: typed text is shortened per platform (fake chats, recording client; no network)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import Settings
from mediaguru.drafting import place_links
from mediaguru.errors import ValidationError
from mediaguru.models import Post, PostResult, Report
from mediaguru.platforms import build
from tests.pipelines.test_arxiv import FakeChat, Router

runner = CliRunner()
HINT = "pass --fit to shorten it with the LLM"
LONG = " ".join(["abcdefghi"] * 31) + "xyz"  # 312 characters: over X (280), under LinkedIn (3000)
SHORT = " ".join(["abcdefghi"] * 27) + "xyz"  # 272 characters
assert len(LONG) == 312
assert len(SHORT) == 272


class RecordingMG:
    """Just what ``post`` uses of ``MediaGuru``: validates like the real platforms and records every call."""

    calls: list[tuple[str, tuple[str, ...], bool]] = []

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()

    def post(self, text: str, media: Any = None, **kw: Any) -> Report:
        to: list[str] = kw["to"]
        dry_run: bool = kw["dry_run"]
        RecordingMG.calls.append((text, tuple(to), dry_run))
        problems = [p for n in to for p in build(n, self.settings).validate(Post(text=text))]
        if problems:
            raise ValidationError("; ".join(problems))
        return Report(tuple(PostResult(n, ok=True, id=f"{n}-1", url=f"https://{n}/1", dry_run=dry_run) for n in to))


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    RecordingMG.calls = []
    monkeypatch.setattr(cli, "MediaGuru", RecordingMG)
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.chdir(tmp_path)


def chats(monkeypatch: pytest.MonkeyPatch, *made: FakeChat) -> Router:
    router = Router(*made)
    monkeypatch.setattr("mediaguru.drafting.default_chat", router)
    return router


def run(*args: str) -> Any:
    return runner.invoke(cli.app, list(args))


def sent() -> list[tuple[str, tuple[str, ...]]]:
    """``(text, platforms)`` of every real send (dry runs excluded)."""
    return [(text, to) for text, to, dry in RecordingMG.calls if not dry]


def test_post_without_fit_hints_at_fit_for_an_over_limit_text(monkeypatch: pytest.MonkeyPatch) -> None:
    router = chats(monkeypatch)
    res = run("post", LONG, "--plain", "--to", "x")
    assert res.exit_code == 2
    assert "error:" in res.stderr
    assert "text is 312 characters weighted; X allows 280" in " ".join(
        res.stderr.split()
    )  # the existing validation failure
    assert HINT in " ".join(res.stderr.split())
    assert router.made == []
    assert RecordingMG.calls == [(LONG, ("x",), True)]  # the preflight only: nothing was sent


def test_post_fit_shortens_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    router = chats(monkeypatch, FakeChat(SHORT))
    res = run("post", LONG, "--plain", "--to", "x", "--to", "linkedin", "--fit", "--dry-run")
    assert res.exit_code == 0, res.output
    assert len(router.made) == 1  # LinkedIn fits: only X asked for a chat
    assert RecordingMG.calls == [
        (SHORT, ("x",), True),  # preflight
        (LONG, ("linkedin",), True),
        (SHORT, ("x",), True),  # the dry run itself
        (LONG, ("linkedin",), True),
    ]
    assert sent() == []
    assert res.stderr.splitlines() == ["x: 312 -> 272/280"]
    assert f"x: {SHORT}\n" in res.stdout  # a dry run shows the fitted text, only for the platform that was fitted
    assert LONG not in res.stdout
    assert "dry-run ok" in res.stdout


def test_post_fit_sends_the_fitted_text(monkeypatch: pytest.MonkeyPatch) -> None:
    chats(monkeypatch, FakeChat(SHORT))
    res = run("post", LONG, "--plain", "--to", "x", "--to", "linkedin", "--fit")
    assert res.exit_code == 0, res.output
    assert sent() == [(SHORT, ("x",)), (LONG, ("linkedin",))]


def test_post_fit_leaves_a_fitting_text_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    router = chats(monkeypatch)
    res = run("post", "short text", "--plain", "--to", "x", "--to", "linkedin", "--fit")
    assert res.exit_code == 0, res.output
    assert router.made == []
    assert sent() == [("short text", ("x", "linkedin"))]  # still one group: same text
    assert not res.stderr


def test_post_fit_failure_exits_with_the_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = FakeChat(LONG, LONG, LONG)  # the model never shortens it
    chats(monkeypatch, chat)
    res = run("post", LONG, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 2
    assert "Traceback" not in res.output
    assert "text is 312 characters weighted; X allows 280" in " ".join(res.stderr.split())
    assert len(chat.prompts) == 3
    assert HINT not in " ".join(res.stderr.split())  # --fit was given: the hint would be misleading
    assert "x: could not shorten the text:" in res.stderr
    assert sent() == []
    assert RecordingMG.calls == [(LONG, ("x",), True)]


def test_post_fit_without_an_llm_exits_with_the_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_llm(_settings: object) -> Any:
        from mediaguru.errors import ConfigError  # noqa: PLC0415

        raise ConfigError("no LLM in this test")

    monkeypatch.setattr("mediaguru.drafting.default_chat", no_llm)
    res = run("post", LONG, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 2
    assert "Traceback" not in res.output
    assert "text is 312 characters weighted; X allows 280" in " ".join(res.stderr.split())
    assert sent() == []


def test_post_fit_json_keeps_stdout_pure(monkeypatch: pytest.MonkeyPatch) -> None:
    chats(monkeypatch, FakeChat(SHORT))
    res = run("--json", "post", LONG, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["ok"] is True
    assert res.stderr.splitlines() == ["x: 312 -> 272/280", f"x: {SHORT}"]
    assert sent() == [(SHORT, ("x",))]


def test_post_fit_real_send_shows_the_fitted_text_on_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    chats(monkeypatch, FakeChat(SHORT))
    res = run("post", LONG, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 0, res.output
    assert res.stderr.splitlines() == ["x: 312 -> 272/280", f"x: {SHORT}"]
    assert SHORT not in res.stdout  # stdout keeps only the report


def test_post_fit_does_not_move_links(monkeypatch: pytest.MonkeyPatch) -> None:
    head = "Great paper on risk " + "b" * 150
    typed = f"{head} https://example.com/paper discussion {'c' * 100} #risk #quant"
    reply = f"Great paper on risk {'b' * 100} https://example.com/paper discussion {'c' * 60} #risk #quant"
    assert place_links(reply) != reply  # a link re-placement would change this reply
    chats(monkeypatch, FakeChat(reply))
    res = run("post", typed, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 0, res.output
    assert sent() == [(reply, ("x",))]  # exactly what the model returned: typed text is never re-arranged
    assert res.stderr.splitlines() == ["x: 319 -> 229/280", f"x: {reply}"]


def test_post_fit_shortens_a_linkedin_text(monkeypatch: pytest.MonkeyPatch) -> None:
    long_li = " ".join(["abcdefghi"] * 310)  # 3099 characters
    short_li = " ".join(["abcdefghi"] * 290)  # 2899 characters
    assert (len(long_li), len(short_li)) == (3099, 2899)
    chats(monkeypatch, FakeChat(short_li))
    res = run("post", long_li, "--plain", "--to", "linkedin", "--fit")
    assert res.exit_code == 0, res.output
    assert sent() == [(short_li, ("linkedin",))]
    assert res.stderr.splitlines()[0] == "linkedin: 3099 -> 2899/3000"


def test_post_fit_contains_an_unexpected_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_settings: object) -> Any:
        raise RuntimeError("provider exploded")

    monkeypatch.setattr("mediaguru.drafting.default_chat", broken)
    res = run("post", LONG, "--plain", "--to", "x", "--fit")
    assert res.exit_code == 2
    assert "Traceback" not in res.output
    assert "text is 312 characters weighted; X allows 280" in " ".join(res.stderr.split())
    assert HINT not in " ".join(res.stderr.split())
    assert sent() == []
    assert RecordingMG.calls == [(LONG, ("x",), True)]


def test_post_without_fit_gives_no_hint_for_a_failure_that_is_not_the_length() -> None:
    res = run("post", "   ", "--plain", "--to", "x")
    assert res.exit_code == 2
    assert "post has no text and no media" in " ".join(res.stderr.split())
    assert HINT not in " ".join(res.stderr.split())
