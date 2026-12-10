"""Regression tests for the fixes made after the adversarial reviews of ``/arxiv``, ``/resume`` and ``/scheduler``."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines import web
from mediaguru.pipelines.arxiv import ArxivResumePost, external_article
from mediaguru.pipelines.publishing import ensure_link
from tests.pipelines.test_arxiv import StubMG, settings
from tests.pipelines.test_link_resume import LINK

runner = CliRunner()


# -- /arxiv LINK is hardened like /resume -------------------------------------------------------------------------


@pytest.mark.parametrize("link", ["http://[abc", "https://example.com:80a/x.pdf", "https://example.com/\x00.pdf"])
def test_external_article_turns_a_malformed_address_into_a_validation_error(link: str) -> None:
    with pytest.raises(ValidationError, match="not a valid link"):
        external_article(link)


def test_external_article_refuses_credentials_in_the_link() -> None:
    with pytest.raises(ValidationError, match="user name or password"):
        external_article("https://user:secret@example.com/a.pdf")


async def test_the_arxiv_client_refuses_private_addresses(tmp_path: Path) -> None:
    svc = ArxivResumePost(StubMG(settings(tmp_path)))  # type: ignore[arg-type]
    client = svc._client()
    try:
        assert web.refuse_private in client.event_hooks["request"]
    finally:
        await client.aclose()


# -- upper-case schemes and empty tweets ---------------------------------------------------------------------------


def draft_of(text: str, platform: str = "linkedin", parts: tuple[str, ...] = ()) -> Draft:
    return Draft(platform, None, text, len(text), 3000 if platform == "linkedin" else 280, parts=parts)


def test_ensure_link_sees_an_upper_case_scheme(tmp_path: Path) -> None:
    link = "HTTPS://example.com/articles/rates"
    out = ensure_link(draft_of(f"Read {link} now #quant"), link, settings=settings(tmp_path))
    assert out.text.count(link) == 1
    assert out.text.endswith("#quant")
    again = ensure_link(out, link, settings=settings(tmp_path))
    assert again is out


def test_a_thread_tweet_that_was_only_the_link_is_dropped(tmp_path: Path) -> None:
    parts = (f"first {LINK}", f"{LINK}", "last #q")
    d = Draft("x", None, "\n---\n".join(parts), 10, 280, parts=parts)
    out = ensure_link(d, LINK, settings=settings(tmp_path))
    assert out.parts == ("first", f"last\n\n{LINK}\n\n#q")


def test_a_thread_tweet_left_with_only_its_number_is_dropped(tmp_path: Path) -> None:
    parts = ("1/ a", f"2/ {LINK}", f"3/ c {LINK}")
    d = Draft("x", None, "\n---\n".join(parts), 10, 280, parts=parts)
    out = ensure_link(d, LINK, settings=settings(tmp_path))
    assert out.parts == ("1/ a", f"3/ c\n\n{LINK}")
    assert not out.problems or all("no text" not in p for p in out.problems)


# -- chat plumbing ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tokens", [["9" * 5000], ["12345"], ["dry", "99999"]])
def test_scheduler_days_with_absurd_digits_are_a_usage_error_not_a_crash(tokens: list[str]) -> None:
    assert cli._scheduler_args(tokens) is None


def test_scheduler_days_up_to_four_digits_reach_the_service() -> None:
    assert cli._scheduler_args(["9999"]) == (False, 9999)


class NoSession:
    def __init__(self, settings: object) -> None:
        self.settings = settings
        self.image_prompt = None


def test_arxiv_without_its_extra_is_a_config_error_line_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setattr(cli, "DraftSession", NoSession)
    monkeypatch.setitem(__import__("sys").modules, "mediaguru.pipelines.arxiv", None)
    res = runner.invoke(cli.app, ["chat"], input="/arxiv\n/help\n/quit\n")
    assert res.exception is None or isinstance(res.exception, SystemExit)
    assert "mediaguru[arxiv]" in res.output.replace("\n", " ")
    assert "/resume" in res.output  # the chat went on


async def test_the_scheduler_runner_without_the_arxiv_extra_says_how_to_install_it(tmp_path: Path) -> None:
    from mediaguru.config import ScheduleEntry
    from mediaguru.pipelines.scheduler import SchedulerPost

    mg = StubMG(settings(tmp_path))
    svc = SchedulerPost(mg, schedule=(ScheduleEntry(__import__("datetime").time(23, 0), "/arxiv"),))  # type: ignore[arg-type]
    runner_ = svc._runner("/arxiv")
    import sys

    saved = sys.modules.get("mediaguru.pipelines.arxiv")
    sys.modules["mediaguru.pipelines.arxiv"] = None  # type: ignore[assignment]
    try:
        with pytest.raises(ConfigError, match=r"mediaguru\[arxiv\]"):
            await runner_(True, False)  # noqa: FBT003
    finally:
        sys.modules["mediaguru.pipelines.arxiv"] = saved  # type: ignore[assignment]
