"""``mediaguru review``: the CLI around ``review_all`` (real store in ``tmp_path``, scripted fake chats; no network)."""

from __future__ import annotations

import io
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError
from mediaguru.pipelines.review import DUE_NOW
from mediaguru.scheduled_posts import SavedPost, ScheduledStore
from tests.pipelines.test_arxiv import FakeChat, Router

runner = CliRunner()
WHEN = datetime(2099, 12, 20, 9, 0)  # noqa: DTZ001 - far future: a fix is never "due now"
LI_X = "===LINKEDIN===\nfixed li\n===X===\nx text\n"


class DownChat(FakeChat):
    """A chat whose LLM is unreachable."""

    async def achat(self, prompt: str) -> str:
        raise ConfigError("LLM request failed: down")


class CtrlC(FakeChat):
    """The user presses Ctrl+C while this chat waits for the model."""

    async def achat(self, prompt: str) -> str:
        raise KeyboardInterrupt


def one_line(text: str) -> str:
    return " ".join(text.split())


def table_row(stdout: str, subject: str) -> str:
    """The one table line (stdout only) that shows ``subject``, cells joined by single spaces."""
    [line] = [ln for ln in stdout.splitlines() if subject in ln]
    return one_line(line.replace("│", " "))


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
    assert "Reviewed posts" in res.stdout
    row = table_row(res.stdout, "the subject")
    assert row.endswith("fixed linkedin")
    assert "1 reviewed" in res.stdout
    assert "1 fixed" in res.stdout
    assert "fixed li" in saved_file(tmp_path, post).read_text(encoding="utf-8")


def test_review_dry_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = add(tmp_path)
    before = saved_file(tmp_path, post).read_bytes()
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review", "--dry"])
    assert res.exit_code == 0, res.output
    assert table_row(res.stdout, "the subject").endswith("would fix linkedin")
    assert "1 reviewed · 1 would fix · 0 unchanged · 0 errors" in one_line(res.stdout)
    assert saved_file(tmp_path, post).read_bytes() == before
    assert not list((tmp_path / "scheduled").glob(f"{post.id}.bak*"))


def test_review_caption_counts_ok_and_unchanged_posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    # a later time: pending() lists it second, so the chats below are handed out in the order they are written
    ScheduledStore(tmp_path).add(WHEN + timedelta(minutes=1), "too long", [draft("linkedin", "a" * 3001)])
    fit = FakeChat(*["a" * 3001] * 3)  # the over-limit post: the fit fails first, then its review
    router = chats(monkeypatch, FakeChat("NO ISSUES"), fit, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert len(fit.prompts) == 3
    assert len(router.made) == 3
    assert "2 reviewed · 0 fixed · 1 unchanged · 0 errors" in one_line(res.stdout)
    assert " ok " in f"{table_row(res.stdout, 'the subject')} "
    assert " unchanged " in f"{table_row(res.stdout, 'too long')} "


def test_review_json_dry_shows_the_proposed_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["--json", "review", "--dry"])
    assert res.exit_code == 0, res.output
    [item] = json.loads(res.stdout)
    drafts, previous = item.pop("drafts"), item.pop("previous")
    assert item == {
        "id": post.id,
        "when": WHEN.isoformat(),
        "subject": "the subject",
        "status": "fixed",
        "applied": False,
        "changes": ["linkedin"],
        "detail": None,
    }
    assert [(d["platform"], d["text"]) for d in drafts] == [("linkedin", "fixed li"), ("x", "x text")]
    assert [(d["platform"], d["text"]) for d in previous] == [("linkedin", "li text"), ("x", "x text")]


def test_review_json_applied_fix_shows_new_and_previous_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["--json", "review"])
    assert res.exit_code == 0, res.output
    [item] = json.loads(res.stdout)
    assert (item["status"], item["applied"]) == ("fixed", True)
    assert [d["text"] for d in item["drafts"]] == ["fixed li", "x text"]
    assert [d["text"] for d in item["previous"]] == ["li text", "x text"]


def test_review_table_shows_changes_and_the_due_now_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    due = datetime.now() - timedelta(minutes=5)  # noqa: DTZ005
    ScheduledStore(tmp_path).add(due, "due", [draft("linkedin", "li text"), draft("x", "x text")])
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    text = one_line(res.stdout.replace("│", " "))
    assert "linkedin" in text
    assert one_line(DUE_NOW) in text


def test_review_ctrl_c_says_stopped_with_the_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), CtrlC())
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 130
    assert "stopped: 1 reviewed, 1 fixed" in res.output
    assert not list((tmp_path / "scheduled").glob("*.running"))


def test_review_warns_about_a_stale_running_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ScheduledStore(tmp_path)
    post = add(tmp_path)
    assert store.claim(post)
    running = tmp_path / "scheduled" / f"{post.id}.running"
    ago = time.time() - 2 * 3600
    os.utime(running, (ago, ago))
    chats(monkeypatch)
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert running.name in one_line(res.stderr)


def test_review_json_without_posts() -> None:
    res = runner.invoke(cli.app, ["--json", "review"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == []


def test_review_error_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, DownChat())
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 1
    assert " error " in f"{table_row(res.stdout, 'the subject')} "
    assert "down" in one_line(res.stdout.replace("│", " "))
    assert "1 errors" in res.stdout


def test_review_selected_ids_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = add(tmp_path)
    second = add(tmp_path)
    router = chats(monkeypatch, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["--json", "review", second.id])
    assert res.exit_code == 0, res.output
    assert [r["id"] for r in json.loads(res.stdout)] == [second.id]
    assert len(router.made) == 1
    assert first.id in {p.id for p in ScheduledStore(tmp_path).pending()}  # still there, just not reviewed


def test_review_unknown_id_exit_2() -> None:
    res = runner.invoke(cli.app, ["review", "nope"])
    assert res.exit_code == 2
    assert "error:" in res.output
    assert "nope" in res.output


def test_the_help_mentions_the_option() -> None:
    res = runner.invoke(cli.app, ["review", "--help"])
    assert "--dry" in res.output
    assert "scheduled_list" in res.output


def progress(stderr: str) -> list[str]:
    """The ``[i/n] ...`` progress lines on stderr, one string per post (a reason may sit on an indented line)."""
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    return [one_line(ln) for ln in lines if ln.startswith("[")]


def test_review_prints_progress_for_each_post_to_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ScheduledStore(tmp_path).add(WHEN, "first subject", [draft("linkedin", "li text"), draft("x", "x text")])
    ScheduledStore(tmp_path).add(WHEN + timedelta(days=1), "second subject", [draft("linkedin", "li text")])
    chats(monkeypatch, FakeChat(LI_X), FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    first, second = progress(res.stderr)
    assert first.startswith("[1/2]")
    assert "fixed" in first
    assert "first subject" in first
    assert "linkedin" in first
    assert first.endswith("s")
    assert second.startswith("[2/2]")
    assert " ok " in f"{second} "
    assert "second subject" in second
    assert "[1/2]" not in res.stdout
    assert "Reviewed posts" in res.stdout


def test_review_json_keeps_stdout_pure_and_reports_progress_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["--json", "review", "--dry"])
    assert res.exit_code == 0, res.output
    assert len(json.loads(res.stdout)) == 2
    first, second = progress(res.stderr)
    assert first.startswith("[1/2]")
    assert second.startswith("[2/2]")


def test_review_progress_prints_the_subject_literally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ScheduledStore(tmp_path).add(WHEN, "[bold]x[/] [red]y", [draft("linkedin", "li text")])
    chats(monkeypatch, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    [line] = progress(res.stderr)
    assert "[bold]x[/] [red]y" in line


def test_review_dry_progress_says_would_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review", "--dry"])
    assert res.exit_code == 0, res.output
    [line] = progress(res.stderr)
    assert "would fix" in line
    assert "fixed" not in line


def test_review_progress_shows_the_reason_of_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    chats(monkeypatch, DownChat())
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 1
    text = one_line(res.stderr)
    assert "[1/1]" in text
    assert "error" in text
    assert "LLM request failed: down" in text


def test_review_progress_shows_the_reason_of_an_unchanged_post(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ScheduledStore(tmp_path).add(WHEN, "too long", [draft("linkedin", "a" * 3001)])
    fit = FakeChat(*["a" * 3001] * 3)
    chats(monkeypatch, fit, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert len(fit.prompts) == 3
    text = one_line(res.stderr)
    assert "unchanged" in text
    assert "still has problems" in text


def test_review_progress_shows_the_due_now_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    due = datetime.now() - timedelta(minutes=5)  # noqa: DTZ005
    ScheduledStore(tmp_path).add(due, "due", [draft("linkedin", "li text"), draft("x", "x text")])
    chats(monkeypatch, FakeChat(LI_X))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert one_line(DUE_NOW) in one_line(res.stderr)


def test_review_empty_queue_prints_no_progress() -> None:
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert not res.stderr.strip()


def test_review_ctrl_c_stops_the_progress_and_keeps_the_lines_so_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), CtrlC())
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 130
    [first] = progress(res.stderr)
    assert first.startswith("[1/2]")
    assert "stopped: 1 reviewed, 1 fixed" in res.stdout


ERASE_LINE = "\x1b[2K"


def terminal_stderr(monkeypatch: pytest.MonkeyPatch) -> tuple[Console, io.StringIO]:
    """Replace the CLI's stderr console by one that believes it is a terminal (so the spinner really runs)."""
    buffer = io.StringIO()
    console = Console(file=buffer, force_terminal=True, width=100, color_system=None)
    monkeypatch.setattr(cli, "err", console)
    return console, buffer


def test_review_shows_a_spinner_on_a_terminal_and_replaces_it_by_the_result_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), FakeChat("NO ISSUES"))
    console, buffer = terminal_stderr(monkeypatch)
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    shown = buffer.getvalue()
    spinner = shown.index("[1/2] reviewing the subject")
    erased = shown.index(ERASE_LINE, spinner)
    assert shown.index("[1/2] \u2714 fixed", erased) > erased
    assert "[2/2] reviewing the subject" in shown
    assert "[2/2] \u2714 ok" in shown
    assert not console._live_stack  # noqa: SLF001 - the spinner is gone
    assert "reviewing" not in res.stdout


def test_review_json_with_a_terminal_stderr_keeps_stdout_pure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), FakeChat("NO ISSUES"))
    _console, buffer = terminal_stderr(monkeypatch)
    res = runner.invoke(cli.app, ["--json", "review"])
    assert res.exit_code == 0, res.output
    assert len(json.loads(res.stdout)) == 2
    assert "[1/2] reviewing" in buffer.getvalue()


def test_review_ctrl_c_removes_the_spinner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add(tmp_path)
    add(tmp_path)
    chats(monkeypatch, FakeChat(LI_X), CtrlC())
    console, buffer = terminal_stderr(monkeypatch)
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 130
    assert "[2/2] reviewing" in buffer.getvalue()
    assert not console._live_stack  # noqa: SLF001 - the spinner is gone
    assert res.stdout.strip() == "stopped: 1 reviewed, 1 fixed"


def test_review_fits_a_saved_post_over_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    post = ScheduledStore(tmp_path).add(WHEN, "the subject", [draft("linkedin", "li text"), draft("x", "x" * 300)])
    fit = FakeChat("a short X post")
    router = chats(monkeypatch, fit, FakeChat("NO ISSUES"))
    res = runner.invoke(cli.app, ["review"])
    assert res.exit_code == 0, res.output
    assert len(fit.prompts) == 1
    assert len(router.made) == 2
    assert table_row(res.stdout, "the subject").endswith("fixed x")
    saved = saved_file(tmp_path, post).read_text(encoding="utf-8")
    assert "a short X post" in saved
    assert "x" * 300 not in saved
