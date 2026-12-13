"""Tests for ``mediaguru.pipelines.review`` (real store in ``tmp_path``, scripted fake chats; no LLM, no network)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mediaguru.config import Settings
from mediaguru.drafting import Draft, place_links
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.review import DUE_NOW, FIX_DISCARDED, ReviewResult, post_view, review_all, review_post
from mediaguru.scheduled_posts import SavedPost, ScheduledStore
from tests.pipelines.test_arxiv import FakeChat, Router

WHEN = datetime(2099, 12, 20, 9, 0)  # noqa: DTZ001 - far future: a fix is never "due now"
LI_X = "===LINKEDIN===\nfixed li\n===X===\nx text\n"


class DownChat(FakeChat):
    """A chat whose LLM is unreachable."""

    async def achat(self, prompt: str) -> str:
        raise ConfigError("LLM request failed: down")


def settings(tmp_path: Path) -> Settings:
    return Settings(env={}, data_dir=tmp_path, platforms=("linkedin", "x"), languages=("pt-BR", "en-US"))


def saved(platform: str, text: str, language: str | None = None, *, parts: tuple[str, ...] = ()) -> Draft:
    return Draft(platform, language, text, len(text), 3000 if platform == "linkedin" else 280, (), parts)


def pair(li: str = "li text", x: str = "x text") -> list[Draft]:
    return [saved("linkedin", li), saved("x", x)]


def add(store: ScheduledStore, drafts: list[Draft] | None = None, **kw: object) -> SavedPost:
    return store.add(WHEN, "subject", drafts or pair(), **kw)  # type: ignore[arg-type]


def files(tmp_path: Path, post: SavedPost, suffix: str) -> Path:
    return tmp_path / "scheduled" / f"{post.id}{suffix}"


def backups(tmp_path: Path, post: SavedPost) -> list[Path]:
    return list((tmp_path / "scheduled").glob(f"{post.id}.bak*"))


def test_post_view_keeps_only_post_slots(tmp_path: Path) -> None:
    view = post_view(settings(tmp_path), [saved("x", "a", "en"), saved("x", "b", "pt")])
    assert view.platforms == ("x",)
    assert view.languages == ("en", "pt")
    assert view.create_image is False


def test_post_view_without_languages_and_platform_order(tmp_path: Path) -> None:
    view = post_view(settings(tmp_path), [saved("x", "a"), saved("linkedin", "b")])
    assert view.platforms == ("linkedin", "x")
    assert view.languages == ()


async def test_ok_when_no_issues(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)
    before = files(tmp_path, post, ".json").read_bytes()
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat("NO ISSUES")))
    assert result == ReviewResult(post, "ok", post.drafts, (), False, None)
    assert files(tmp_path, post, ".json").read_bytes() == before
    assert not backups(tmp_path, post)


async def test_fixed_is_written(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    image = tmp_path / "pic.png"
    image.write_bytes(b"png")
    post = add(store, image=image, alt="alt text")
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(LI_X)))
    assert result.status == "fixed"
    assert result.applied is True
    assert result.changes == ("linkedin",)
    assert [d.text for d in result.drafts] == ["fixed li", "x text"]
    [now] = store.pending()
    assert [d.text for d in now.drafts] == ["fixed li", "x text"]
    assert backups(tmp_path, post)
    assert (now.image, now.alt, now.when) == (post.image, "alt text", WHEN)


async def test_dry_does_not_write(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)
    before = files(tmp_path, post, ".json").read_bytes()
    result = await review_post(settings(tmp_path), store, post, dry=True, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied, result.changes) == ("fixed", False, ("linkedin",))
    assert [d.text for d in result.drafts] == ["fixed li", "x text"]
    assert files(tmp_path, post, ".json").read_bytes() == before
    assert not backups(tmp_path, post)


async def test_link_only_fix_needs_no_model_change(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, pair(li="see https://a.io now"))
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat("NO ISSUES")))
    assert (result.status, result.applied, result.changes) == ("fixed", True, ("linkedin",))
    [now] = store.pending()
    assert now.drafts[0].text == "see now\n\nhttps://a.io"


async def test_thread_stays_thread(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, [saved("x", "hook\n---\nsecond", parts=("hook", "second"))])
    reply = "===X===\nnew hook\n---\nnew second\n"
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(reply)))
    assert result.status == "fixed"
    [now] = store.pending()
    assert now.drafts[0].parts == ("new hook", "new second")


@pytest.mark.parametrize(
    ("saved_li", "reply"),
    [
        ("li text", f"===LINKEDIN===\n{'a' * 3001}\n===X===\nx text\n"),  # over the limit
        ("paper https://example.com/paper", "===LINKEDIN===\nthe paper, no link\n===X===\nx text\n"),  # link dropped
    ],
)
async def test_discarded_fix_keeps_the_original(tmp_path: Path, saved_li: str, reply: str) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, pair(li=place_links(saved_li)))
    before = files(tmp_path, post, ".json").read_bytes()
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(reply)))
    assert (result.status, result.applied, result.changes, result.detail) == ("unchanged", False, (), FIX_DISCARDED)
    assert result.drafts == post.drafts
    assert files(tmp_path, post, ".json").read_bytes() == before
    assert not backups(tmp_path, post)


async def test_only_metadata_changed_is_ok_and_writes_nothing(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    old = [Draft("linkedin", None, "li text", 99, 1300, ()), Draft("x", None, "x text", 99, 140, ())]
    post = add(store, old)
    before = files(tmp_path, post, ".json").read_bytes()
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat("NO ISSUES")))
    assert (result.status, result.applied, result.changes, result.detail) == ("ok", False, (), None)
    assert files(tmp_path, post, ".json").read_bytes() == before
    assert not backups(tmp_path, post)


async def test_fixed_post_that_is_already_due_warns_about_the_runner(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(datetime.now() - timedelta(minutes=5), "subject", pair())  # noqa: DTZ005
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied, result.detail) == ("fixed", True, DUE_NOW)


async def test_fixed_future_post_has_no_detail(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(datetime.now() + timedelta(days=30), "subject", pair())  # noqa: DTZ005
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied, result.detail) == ("fixed", True, None)


async def test_dry_due_post_has_no_runner_warning(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(datetime.now() - timedelta(minutes=5), "subject", pair())  # noqa: DTZ005
    result = await review_post(settings(tmp_path), store, post, dry=True, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied, result.detail) == ("fixed", False, None)


async def test_review_all_reports_each_result_as_it_goes(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    add(store)
    seen: list[ReviewResult] = []
    results = await review_all(
        settings(tmp_path), store, chat_factory=Router(FakeChat("NO ISSUES"), FakeChat(LI_X)), on_result=seen.append
    )
    assert seen == results
    assert [r.status for r in seen] == ["ok", "fixed"]


async def test_review_all_announces_each_post_before_its_review(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    add(store)
    order = store.pending()
    events: list[str] = []

    class Spy(FakeChat):
        def __init__(self, name: str) -> None:
            super().__init__("NO ISSUES")
            self.name = name

        async def achat(self, prompt: str) -> str:
            events.append(f"chat {self.name}")
            return await super().achat(prompt)

    def on_start(index: int, total: int, post: SavedPost) -> None:
        events.append(f"start {index}/{total} {post.id}")

    await review_all(
        settings(tmp_path),
        store,
        chat_factory=Router(Spy("1"), Spy("2")),
        on_start=on_start,
        on_result=lambda r: events.append(f"result {r.post.id}"),
    )
    assert events == [
        f"start 1/2 {order[0].id}",
        "chat 1",
        f"result {order[0].id}",
        f"start 2/2 {order[1].id}",
        "chat 2",
        f"result {order[1].id}",
    ]


async def test_review_all_counts_only_the_selected_posts(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    second = add(store)
    started: list[tuple[int, int, str]] = []
    await review_all(
        settings(tmp_path),
        store,
        (second.id,),
        chat_factory=Router(FakeChat("NO ISSUES")),
        on_start=lambda i, n, post: started.append((i, n, post.id)),
    )
    assert started == [(1, 1, second.id)]


async def test_unknown_id_calls_no_callback(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    started: list[int] = []
    with pytest.raises(ValidationError, match="no scheduled post with id nope"):
        await review_all(
            settings(tmp_path),
            store,
            ("nope",),
            chat_factory=Router(),
            on_start=lambda i, _n, _post: started.append(i),
        )
    assert started == []


async def test_post_over_its_limit_is_unchanged_never_ok(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, pair(li="a" * 3001))
    fit, chat = FakeChat(*["a" * 3001] * 3), FakeChat("NO ISSUES")  # the fit cannot shorten it, then the review
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(fit, chat))
    assert len(fit.prompts) == 3
    assert len(chat.prompts) == 1
    assert (result.status, result.applied) == ("unchanged", False)
    assert result.detail is not None
    assert "linkedin" in result.detail
    assert result.drafts == post.drafts
    assert not backups(tmp_path, post)


async def test_discarded_fix_with_problems_is_unchanged(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, pair(li="a" * 3001))
    too_long = f"===LINKEDIN===\n{'b' * 3001}\n===X===\nx text\n"
    fit = FakeChat(*["a" * 3001] * 3)  # the fit cannot shorten the saved text either
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(fit, FakeChat(too_long)))
    assert len(fit.prompts) == 3
    assert result.status == "unchanged"
    assert result.changes == ()
    assert store.pending()[0].drafts[0].text == "a" * 3001


async def test_llm_down_is_error_and_batch_continues(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    add(store)
    order = [p.id for p in store.pending()]  # ids made in the same second sort by their random suffix
    router = Router(DownChat(), FakeChat(LI_X))
    results = await review_all(settings(tmp_path), store, chat_factory=router)
    assert [r.status for r in results] == ["error", "fixed"]
    assert results[0].detail is not None
    assert "down" in results[0].detail
    assert [r.post.id for r in results] == order


async def test_unexpected_crash_is_an_error_result(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)

    def boom(_settings: object) -> FakeChat:
        raise RuntimeError("bug")

    result = await review_post(settings(tmp_path), store, post, chat_factory=boom)
    assert result.status == "error"
    assert result.detail == "RuntimeError: bug"


async def test_store_oserror_is_an_error_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)

    def disk_full(*_a: object) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(store, "replace_drafts", disk_full)
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied, result.detail) == ("error", False, "disk full")


async def test_unknown_id_raises_before_any_llm_call(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    router = Router()
    with pytest.raises(ValidationError, match="no scheduled post with id nope"):
        await review_all(settings(tmp_path), store, ("nope",), chat_factory=router)
    assert router.made == []


async def test_ids_filter_reviews_only_those(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    add(store)
    second = add(store)
    results = await review_all(settings(tmp_path), store, (second.id,), chat_factory=Router(FakeChat("NO ISSUES")))
    assert [r.post.id for r in results] == [second.id]


async def test_runner_race_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)
    monkeypatch.setattr(store, "replace_drafts", lambda *_a: False)
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(LI_X)))
    assert (result.status, result.applied) == ("unchanged", False)
    assert result.detail is not None
    assert "claimed" in result.detail
    assert result.drafts == post.drafts
    assert result.changes == ()


SPARSE = [saved("linkedin", "li pt", "pt-BR"), saved("x", "x en", "en-US")]
SPARSE_FIX = "===LINKEDIN:pt-BR===\nli pt fixed\n===X:en-US===\nx en fixed\n"


async def test_sparse_post_is_fixed_and_written(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, SPARSE)
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(SPARSE_FIX)))
    assert (result.status, result.applied) == ("fixed", True)
    assert result.changes == ("linkedin/pt-BR", "x/en-US")
    [now] = store.pending()
    assert [(d.platform, d.language, d.text) for d in now.drafts] == [
        ("linkedin", "pt-BR", "li pt fixed"),
        ("x", "en-US", "x en fixed"),
    ]


async def test_sparse_post_with_no_issues_is_ok(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store, SPARSE)
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat("NO ISSUES")))
    assert (result.status, result.applied, result.detail) == ("ok", False, None)


async def test_echo_of_the_original_is_ok_and_writes_nothing(tmp_path: Path) -> None:
    store = ScheduledStore(tmp_path)
    post = add(store)
    before = files(tmp_path, post, ".json").read_bytes()
    echo = "===LINKEDIN===\nli text\n===X===\nx text\n"
    result = await review_post(settings(tmp_path), store, post, chat_factory=Router(FakeChat(echo)))
    assert (result.status, result.applied, result.changes, result.detail) == ("ok", False, (), None)
    assert files(tmp_path, post, ".json").read_bytes() == before
    assert not backups(tmp_path, post)
