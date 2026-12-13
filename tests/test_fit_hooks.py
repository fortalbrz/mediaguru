"""Tests for the fit hooks in ``DraftSession.adraft``, ``publish_drafts`` and the scheduled runner (fake chats)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from mediaguru import drafting
from mediaguru.drafting import Draft, DraftSession, ensure_valid
from mediaguru.errors import ValidationError
from mediaguru.pipelines.publishing import publish_drafts
from mediaguru.pipelines.scheduled_runner import run_due
from mediaguru.scheduled_posts import ScheduledStore
from tests.pipelines.test_arxiv import FakeChat, Router, StubMG, settings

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
