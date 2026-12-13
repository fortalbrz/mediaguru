"""``mediaguru review``: the CLI around ``review_all`` (real store in ``tmp_path``, scripted fake chats; no network)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError
from mediaguru.scheduled_posts import SavedPost, ScheduledStore
from tests.pipelines.test_arxiv import FakeChat, Router

runner = CliRunner()
WHEN = datetime(2026, 12, 20, 9, 0)  # noqa: DTZ001
LI_X = "===LINKEDIN===\nfixed li\n===X===\nx text\n"


class DownChat(FakeChat):
    """A chat whose LLM is unreachable."""

    async def achat(self, prompt: str) -> str:
        raise ConfigError("LLM request failed: down")


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(config))
    monkeypatch.chdir(tmp_path)


def chats(monkeypatch: pytest.MonkeyPatch, *made: FakeChat) -> Router:
    router = Router(*made)
    monkeypatch.setattr("mediaguru.drafting.default_chat", router)
    return router


def draft(platform: str, text: str) -> Draft:
    return Draft(platform, None, text, len(text), 3000 if platform == "linkedin" else 280, (), ())


def add(tmp_path: Path) -> SavedPost:
    return ScheduledStore(tmp_path).add(WHEN, "the subject", [draft("linkedin", "li text"), draft("x", "x text")])


def saved_file(tmp_path: Path, post: SavedPost) -> Path:
    return tmp_path / "scheduled" / f"{post.id}.json"


def test_review_no_posts() -> None:
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert "no scheduled posts" in res.output


def test_review_fixes_and_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert "Reviewed posts" in res.output
    assert "the subject" in res.output
    assert "fixed" in res.output
    assert "1 reviewed" in res.output
    assert "1 fixed" in res.output
    assert "fixed li" in saved_file(tmp_path, post).read_text(encoding="utf-8")


def test_review_dry_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = add(tmp_path)
    before = saved_file(tmp_path, post).read_bytes()
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review", "--dry"])
    assert res.exit_code == 0, res.output
    assert "would fix" in res.output
    assert saved_file(tmp_path, post).read_bytes() == before
    assert not list((tmp_path / "scheduled").glob(f"{post.id}.bak*"))


def test_review_ok_and_unchanged_captions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert "ok" in res.output
    assert "1 reviewed" in res.output
    assert "0 fixed" in res.output


def test_review_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["--json", "review", "--dry"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == [
        {
            "id": post.id,
            "when": WHEN.isoformat(),
            "subject": "the subject",
            "status": "fixed",
            "applied": False,
            "changes": ["linkedin"],
            "detail": None,
        }
    ]


def test_review_json_without_posts() -> None:
    res = runner.invoke(cli.app, ["--json", "review"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == []


def test_review_error_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, DownChat())
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 1
    assert "error" in res.output
    assert "down" in res.output.replace("\n", " ")
    assert "1 errors" in res.output


def test_review_selected_ids_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = add(tmp_path)
    second = add(tmp_path)
    router = chats(monkeypatch, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["--json", "review", second.id])
    assert res.exit_code == 0, res.output
    assert [r["id"] for r in json.loads(res.output)] == [second.id]
    assert len(router.made) == 1
    assert first.id != second.id


def test_review_unknown_id_exit_2() -> None:
    res = runner.invoke(cli.app, ["review", "nope"])
    assert res.exit_code == 2
    assert "error:" in res.output
    assert "nope" in res.output


def test_the_help_mentions_the_option() -> None:
    res = runner.invoke(cli.app, ["review", "--help"])
    assert "--dry" in res.output
    assert "scheduled_list" in res.output
