"""Tests for the fit hooks in ``adraft``, ``publish_drafts``, the runner, saving and review (fake chats)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from mediaguru import cli, drafting
from mediaguru.drafting import Draft, DraftSession, ensure_valid
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.publishing import publish_drafts
from mediaguru.pipelines.review import FIX_DISCARDED, review_post
from mediaguru.pipelines.scheduled_runner import run_due
from mediaguru.scheduled_posts import SavedPost, ScheduledStore
from tests.pipelines.test_arxiv import FakeChat, Router, StubMG, settings
from tests.pipelines.test_review import (
    add as review_add,
    backups as review_backups,
    files as review_files,
    saved as review_saved,
    settings as review_settings,
)

NOW = datetime(2026, 12, 11, 12, 0)  # noqa: DTZ001
LONG_X = "a" * 300
LONG_LINKEDIN = "b" * 3100


def blocks(li: str, x: str) -> str:
    return f"===LINKEDIN===\n{li}\n===X===\n{x}\n"


def over_x() -> Draft:
    return Draft("x", "en-US", LONG_X, len(LONG_X), 280, ())


def never_a_chat(_settings: object) -> None:
    pytest.fail("no chat must be created when nothing is over its limit")


async def test_adraft_shortens_an_over_limit_draft_after_the_normal_pipeline(tmp_path: Path) -> None:
    author = FakeChat(blocks(LONG_LINKEDIN, "x ok"), blocks(LONG_LINKEDIN, "x ok"))  # the author's retry is still over
    fit = FakeChat("a short LinkedIn post")
    router = Router(author, fit)
    drafts = await DraftSession(settings(tmp_path), chat_factory=router).adraft("risk")
    assert router.made == [author, fit]
    assert all(d.ok for d in drafts)
    assert [d.text for d in drafts] == ["a short LinkedIn post", "x ok"]
    ensure_valid(drafts)
    assert len(author.prompts) == 2
    assert len(fit.prompts) == 1


async def test_adraft_makes_no_extra_chat_when_everything_fits(tmp_path: Path) -> None:
    author = FakeChat(blocks("li ok", "x ok"))
    router = Router(author)  # a second chat would raise IndexError
    drafts = await DraftSession(settings(tmp_path), chat_factory=router).adraft("risk")
    assert router.made == [author]
    assert [d.text for d in drafts] == ["li ok", "x ok"]


async def test_adraft_keeps_the_flagged_draft_when_the_fit_fails(tmp_path: Path) -> None:
    author = FakeChat(blocks("li ok", LONG_X), blocks("li ok", LONG_X))
    fit = FakeChat(LONG_X, LONG_X, LONG_X)
    drafts = await DraftSession(settings(tmp_path), chat_factory=Router(author, fit)).adraft("risk")
    assert len(fit.prompts) == 3
    assert [d.ok for d in drafts] == [True, False]
    assert drafts[1].text == LONG_X  # never truncated
    with pytest.raises(ValidationError):
        ensure_valid(drafts)


async def test_publish_drafts_fits_before_the_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router(FakeChat("a short X post"))
    monkeypatch.setattr(drafting, "default_chat", router)
    mg = StubMG(settings(tmp_path))
    [(sent, results)] = await publish_drafts(mg, [over_x()])  # type: ignore[arg-type]
    assert mg.posts == [("x", "a short X post", True), ("x", "a short X post", False)]  # pre-flight, then the send
    assert sent.text == "a short X post"
    assert sent.ok
    assert all(r.ok for r in results)
    assert len(router.made) == 1


async def test_publish_drafts_without_overlong_drafts_creates_no_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(drafting, "default_chat", never_a_chat)
    mg = StubMG(settings(tmp_path))
    text = "New study: https://example.com/p shows momentum decays. Thoughts? #quant"  # a link in the middle
    fine = Draft("x", "en-US", text, 1, 280, ())  # the saved length is stale
    [(sent, _)] = await publish_drafts(mg, [fine])  # type: ignore[arg-type]
    assert sent is fine  # a draft that fits is never rewritten (place_links would move the link)
    assert mg.posts == [("x", text, True), ("x", text, False)]


async def test_publish_drafts_unfittable_fails_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fit = FakeChat(LONG_X, LONG_X, LONG_X)
    monkeypatch.setattr(drafting, "default_chat", Router(fit))
    mg = StubMG(settings(tmp_path), preview_boom={"x": ValidationError("x text is too long")})
    with pytest.raises(ValidationError, match="too long"):
        await publish_drafts(mg, [over_x()])  # type: ignore[arg-type]
    assert len(fit.prompts) == 3
    assert mg.posts == [("x", LONG_X, True)]  # the pre-flight saw the untouched text
    assert mg.sent == []


async def test_runner_retry_keeps_the_fitted_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router(FakeChat("a short X post"))
    monkeypatch.setattr(drafting, "default_chat", router)
    store = ScheduledStore(tmp_path)
    store.add(NOW, "saved", [over_x()])
    mg = StubMG(settings(tmp_path), fail={"x"})
    [first] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert not first.ok
    assert [d.text for d in first.remaining] == ["a short X post"]
    [pending] = store.pending()
    assert [d.text for d in pending.drafts] == ["a short X post"]  # the released file holds the fitted text
    [second] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert not second.ok
    assert len(router.made) == 1  # the retry does not ask the LLM again
    assert mg.sent[-1] == ("x", "a short X post", False)


async def test_runner_preflight_failure_after_a_fit_releases_the_fitted_text_and_never_refits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = Router(FakeChat("a short X post"), FakeChat("another short X post"))  # a second chat is a re-fit
    monkeypatch.setattr(drafting, "default_chat", router)
    store = ScheduledStore(tmp_path)
    store.add(NOW, "saved", [over_x()])
    mg = StubMG(settings(tmp_path), preview_boom={"x": ConfigError("token expired")})
    [first] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert first.error == "token expired"
    assert [d.text for d in first.remaining] == ["a short X post"]
    [pending] = store.pending()
    assert [d.text for d in pending.drafts] == ["a short X post"]  # the file holds the fitted text, not the saved one
    [second] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert second.error == "token expired"
    assert len(router.made) == 1  # round two made no chat
    assert [d.text for d in store.pending()[0].drafts] == ["a short X post"]
    assert mg.posts == [("x", "a short X post", True)] * 2  # both pre-flights saw the same fitted text


async def test_done_record_keeps_the_sent_text_and_the_saved_one_as_fitted_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(drafting, "default_chat", Router(FakeChat("a short X post")))
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "saved", [over_x()])
    mg = StubMG(settings(tmp_path))
    with caplog.at_level("WARNING", logger="mediaguru.pipelines.scheduled_runner"):
        [result] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert result.ok
    assert mg.sent == [("x", "a short X post", False)]
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert [d["text"] for d in done["drafts"]] == ["a short X post"]  # what went out
    assert [d["text"] for d in done["fitted_from"]] == [LONG_X]  # what was saved
    assert [(r.levelname, post.id in r.getMessage(), "x/en-US" in r.getMessage()) for r in caplog.records] == [
        ("WARNING", True, True)
    ]


async def test_done_record_of_a_post_that_needed_no_fit_has_no_fitted_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(drafting, "default_chat", never_a_chat)
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "saved", [Draft("x", "en-US", "fits", 4, 280, ())])
    with caplog.at_level("WARNING", logger="mediaguru.pipelines.scheduled_runner"):
        [result] = await run_due(StubMG(settings(tmp_path)), store, now=lambda: NOW)  # type: ignore[arg-type]
    assert result.ok
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert "fitted_from" not in done
    assert [d["text"] for d in done["drafts"]] == ["fits"]
    assert caplog.records == []


async def test_runner_keeps_a_saved_draft_that_fits_exactly_as_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(drafting, "default_chat", never_a_chat)
    text = "New study: https://example.com/p shows momentum decays. Thoughts? #quant"
    store = ScheduledStore(tmp_path)
    store.add(NOW, "saved", [Draft("x", "en-US", text, 1, 280, ())])
    mg = StubMG(settings(tmp_path), fail={"x"})
    [result] = await run_due(mg, store, now=lambda: NOW)  # type: ignore[arg-type]
    assert not result.ok
    assert mg.sent == [("x", text, False)]
    assert [d.text for d in store.pending()[0].drafts] == [text]


async def test_publish_drafts_does_not_judge_a_text_that_fits_as_saved_on_its_placed_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(drafting, "default_chat", never_a_chat)
    text = "a" * 150 + " https://e.com/p " + "b" * 100 + " #tag"  # weighted 280 as saved, 282 once the link is placed
    fits = Draft("x", "en-US", text, 280, 280, ())
    mg = StubMG(settings(tmp_path))
    [(sent, _)] = await publish_drafts(mg, [fits])  # type: ignore[arg-type]
    assert sent is fits
    assert mg.posts == [("x", text, True), ("x", text, False)]


# -- saving for later (``cli._save_for_later``) -----------------------------------------------------------------


def save(tmp_path: Path, drafts: list[Draft]) -> None:
    mg = StubMG(settings(tmp_path))
    cli._save_for_later(mg, drafts, NOW, subject="s", image=None)  # type: ignore[arg-type]  # noqa: SLF001


def test_save_for_later_fits_an_over_limit_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fit = FakeChat("a short X post")
    router = Router(fit)
    monkeypatch.setattr(drafting, "default_chat", router)
    fits = Draft("linkedin", "en-US", "li ok", 5, 3000, ())
    save(tmp_path, [fits, over_x()])
    assert router.made == [fit]  # only the over-limit draft asked the LLM
    assert len(fit.prompts) == 1
    [post] = ScheduledStore(tmp_path).pending()
    assert [d.text for d in post.drafts] == ["li ok", "a short X post"]
    on_disk = next((tmp_path / "scheduled").glob("*.json")).read_text(encoding="utf-8")
    assert "a short X post" in on_disk
    assert LONG_X not in on_disk
    notes = capsys.readouterr().err
    assert "fitted x/en-US to 14/280" in notes
    assert notes.count("fitted") == 1  # nothing said about the draft that fitted


async def test_save_for_later_fits_from_inside_a_running_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pipeline's confirm step (``/arxiv``, ``/github``, ``/common_topic``) saves from inside its own loop."""
    monkeypatch.setattr(drafting, "default_chat", Router(FakeChat("a short X post")))
    await asyncio.sleep(0)  # we are inside a running loop here
    save(tmp_path, [over_x()])
    assert [d.text for d in ScheduledStore(tmp_path).pending()[0].drafts] == ["a short X post"]
    assert "fitted x/en-US to 14/280" in capsys.readouterr().err


def test_save_for_later_a_note_never_parses_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(drafting, "default_chat", Router(FakeChat("a short X post")))
    save(tmp_path, [Draft("x", "[bold]", LONG_X, 300, 280, ())])
    assert "fitted x/[bold] to 14/280" in capsys.readouterr().err


def test_save_for_later_without_overlong_drafts_creates_no_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(drafting, "default_chat", never_a_chat)
    text = "New study: https://example.com/p shows momentum decays. Thoughts? #quant"
    save(tmp_path, [Draft("x", "en-US", text, 1, 280, ())])
    assert [d.text for d in ScheduledStore(tmp_path).pending()[0].drafts] == [text]  # exactly as given
    assert "fitted" not in capsys.readouterr().err


def test_save_for_later_unfittable_saves_nothing_new_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fit = FakeChat(LONG_X, LONG_X, LONG_X)
    monkeypatch.setattr(drafting, "default_chat", Router(fit))
    flagged = Draft("x", "en-US", LONG_X, 300, 280, ("x text is too long",))
    save(tmp_path, [flagged])  # no new error: the runner will report it
    assert len(fit.prompts) == 3
    [post] = ScheduledStore(tmp_path).pending()
    assert [(d.text, d.problems) for d in post.drafts] == [(LONG_X, ("x text is too long",))]
    err = capsys.readouterr().err
    assert "fitted" not in err
    assert "x/en-US: could not shorten the text: could not fit the x post in 3 attempts" in err
    assert err.count("could not shorten") == 1


def test_save_for_later_failure_note_is_not_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(_settings: object) -> None:
        raise ConfigError("LLM request failed: [bold]down[/bold]")

    monkeypatch.setattr(drafting, "default_chat", down)
    save(tmp_path, [Draft("x", "[bold]", LONG_X, 300, 280, ())])
    assert "x/[bold]: could not shorten the text: LLM request failed: [bold]down[/bold]" in capsys.readouterr().err


# -- review (``review_post``) -----------------------------------------------------------------------------------

SAVED_UNDER_PRO = Draft("x", None, LONG_X, 300, 4000, ())  # saved when the account was "pro": over today's 280


def saved_post(store: ScheduledStore, **kw: object) -> SavedPost:
    return review_add(store, [review_saved("linkedin", "li text"), SAVED_UNDER_PRO], **kw)


async def test_review_fits_a_saved_post_over_the_limit(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = saved_post(store)
    fit, review = FakeChat("a short X post"), FakeChat("NO ISSUES")
    router = Router(fit, review)
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert router.made == [fit, review]  # the fit comes first, the review reads the shortened text
    assert len(fit.prompts) == 1
    assert "a short X post" in review.prompts[0]
    assert LONG_X not in review.prompts[0]
    assert (result.status, result.applied, result.changes, result.detail) == ("fixed", True, ("x",), None)
    assert [d.text for d in result.drafts] == ["li text", "a short X post"]
    assert result.drafts[1].limit == 280  # remeasured against today's limit
    [now] = store.pending()
    assert [d.text for d in now.drafts] == ["li text", "a short X post"]
    assert review_backups(tmp_path, post)


async def test_review_fit_dry_writes_nothing(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = saved_post(store)
    before = review_files(tmp_path, post, ".json").read_bytes()
    router = Router(FakeChat("a short X post"), FakeChat("NO ISSUES"))
    result = await review_post(review_settings(tmp_path), store, post, dry=True, chat_factory=router)
    assert (result.status, result.applied, result.changes) == ("fixed", False, ("x",))
    assert [d.text for d in result.drafts] == ["li text", "a short X post"]
    assert review_files(tmp_path, post, ".json").read_bytes() == before
    assert not review_backups(tmp_path, post)


async def test_review_keeps_refusing_an_over_limit_proposal(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = review_add(store)  # both saved texts fit
    before = review_files(tmp_path, post, ".json").read_bytes()
    review = FakeChat(f"===LINKEDIN===\nli text\n===X===\n{LONG_X}\n")
    router = Router(review)  # a fit chat would be a second one: IndexError
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert router.made == [review]
    assert (result.status, result.applied, result.changes, result.detail) == ("unchanged", False, (), FIX_DISCARDED)
    assert result.drafts == post.drafts
    assert review_files(tmp_path, post, ".json").read_bytes() == before
    assert not review_backups(tmp_path, post)


async def test_review_keeps_a_successful_fit_when_its_proposal_is_refused(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = saved_post(store)
    fit = FakeChat("a short X post")
    review = FakeChat(f"===LINKEDIN===\nli text\n===X===\n{LONG_X}\n")  # an over-limit proposal: refused
    router = Router(fit, review)
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert len(fit.prompts) == 1
    assert len(review.prompts) == 1
    assert (result.status, result.applied, result.changes, result.detail) == ("fixed", True, ("x",), None)
    assert [d.text for d in result.drafts] == ["li text", "a short X post"]
    [now] = store.pending()
    assert [d.text for d in now.drafts] == ["li text", "a short X post"]  # the fitted text, not the proposal
    assert review_backups(tmp_path, post)


MID_LINK = "New study: https://example.com/p shows momentum decays. Thoughts? #quant"  # place_links would move the link
REFUSED = f"===X===\n{LONG_X}\n"  # an over-limit proposal: areview discards it


async def test_review_refused_proposal_never_rewrites_a_post_that_already_fits(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = review_add(store, [review_saved("x", MID_LINK)])
    before = review_files(tmp_path, post, ".json").read_bytes()
    router = Router(FakeChat(REFUSED))  # nothing is over: no fit chat
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert len(router.made) == 1
    assert (result.status, result.applied, result.changes, result.detail) == ("unchanged", False, (), FIX_DISCARDED)
    assert result.drafts == post.drafts
    assert review_files(tmp_path, post, ".json").read_bytes() == before
    assert not review_backups(tmp_path, post)


async def test_review_refused_proposal_writes_only_what_the_fit_shortened(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = review_add(store, [review_saved("linkedin", MID_LINK), SAVED_UNDER_PRO])
    router = Router(FakeChat("a short X post"), FakeChat(f"===LINKEDIN===\n{MID_LINK}\n===X===\n{LONG_X}\n"))
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert (result.status, result.applied, result.changes) == ("fixed", True, ("x",))
    assert [d.text for d in result.drafts] == [MID_LINK, "a short X post"]  # the LinkedIn text keeps its link in place
    assert result.drafts[0] is post.drafts[0]
    assert [d.text for d in store.pending()[0].drafts] == [MID_LINK, "a short X post"]


async def test_review_fit_failure_stays_unchanged_with_problems(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = saved_post(store)
    before = review_files(tmp_path, post, ".json").read_bytes()
    fit, review = FakeChat(LONG_X, LONG_X, LONG_X), FakeChat("NO ISSUES")
    router = Router(fit, review)
    result = await review_post(review_settings(tmp_path), store, post, chat_factory=router)
    assert len(fit.prompts) == 3
    assert (result.status, result.applied, result.changes) == ("unchanged", False, ())
    assert result.detail is not None
    assert result.detail.startswith("still has problems: x:")
    assert result.drafts == post.drafts
    assert review_files(tmp_path, post, ".json").read_bytes() == before
    assert not review_backups(tmp_path, post)


async def test_review_when_the_llm_is_down_is_an_error_result_and_writes_nothing(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = saved_post(store)

    def down(_settings: object) -> None:
        raise ConfigError("LLM request failed: down")

    result = await review_post(review_settings(tmp_path), store, post, chat_factory=down)  # type: ignore[arg-type]
    assert (result.status, result.applied) == ("error", False)  # the fit failure is swallowed, the review one is not
    assert result.detail is not None
    assert "down" in result.detail
    assert not review_backups(tmp_path, post)
