"""Tests for ``mediaguru.pipelines.common_topic`` and ``mediaguru.pipelines.publishing`` (fake chat, stub client)."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mediaguru.config import Settings
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.models import PostResult, Report
from mediaguru.pipelines.common_topic import CommonTopicPost, CommonTopicRun
from mediaguru.pipelines.publishing import PostImage, make_image, publish_drafts, try_make_image
from tests.pipelines.test_arxiv import FakeChat, Router, StubMG

TOPICS = ("market risk", "portfolio construction", "trading psychology")
REPLY = "===LINKEDIN===\nli 🚀\n===X===\nx 🔥\n"


def make(tmp_path: Path, *chats: FakeChat, topics: tuple[str, ...] = TOPICS, seed: int = 1, **kw: object):
    mg = StubMG(Settings(env={}, data_dir=tmp_path, common_topics=topics, **kw))  # type: ignore[arg-type]
    return CommonTopicPost(mg, chat_factory=Router(*chats), rng=random.Random(seed)), mg  # type: ignore[arg-type]  # noqa: S311


# -- configuration ----------------------------------------------------------------------------------------------


def test_common_topics_from_a_semicolon_string(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[llm]\ncommon_topics = " market risk ; ; portfolio construction;market risk;"\n', encoding="utf-8")
    assert Settings.load(cfg, env={}).common_topics == ("market risk", "portfolio construction")


def test_common_topics_default_is_empty_and_a_list_is_tolerated(tmp_path: Path) -> None:
    assert Settings.load(None, env={}).common_topics == ()
    cfg = tmp_path / "c.toml"
    cfg.write_text('[llm]\ncommon_topics = ["a", " b "]\n', encoding="utf-8")
    assert Settings.load(cfg, env={}).common_topics == ("a", "b")


@pytest.mark.parametrize("value", ["5", "[1, 2]", "true", "{a = 1}"])
def test_common_topics_of_the_wrong_type_raise(tmp_path: Path, value: str) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"[llm]\ncommon_topics = {value}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="common_topics"):
        Settings.load(cfg, env={})


# -- pick -------------------------------------------------------------------------------------------------------


def test_pick_returns_a_configured_topic(tmp_path: Path) -> None:
    svc, _ = make(tmp_path)
    assert {svc.pick() for _ in range(50)} == set(TOPICS)  # all of them can come up


def test_pick_is_reproducible_with_a_seeded_rng(tmp_path: Path) -> None:
    a, _ = make(tmp_path, seed=7)
    b, _ = make(tmp_path, seed=7)
    assert [a.pick() for _ in range(5)] == [b.pick() for _ in range(5)]


def test_pick_without_topics_explains_the_setting(tmp_path: Path) -> None:
    svc, _ = make(tmp_path, topics=())
    with pytest.raises(ConfigError, match="common_topics"):
        svc.pick()


def test_default_rng_is_used_when_none_is_given(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path, common_topics=("only",)))  # type: ignore[arg-type]
    assert CommonTopicPost(mg).pick() == "only"  # type: ignore[arg-type]


# -- draft / prepare --------------------------------------------------------------------------------------------


async def test_draft_asks_the_llm_about_the_topic(tmp_path: Path) -> None:
    chat = FakeChat(REPLY)
    svc, _ = make(tmp_path, chat)
    drafts = await svc.draft("market risk")
    assert [d.platform for d in drafts] == ["linkedin", "x"]
    assert "market risk" in chat.prompts[0]


async def test_draft_thread_mode_is_passed_on(tmp_path: Path) -> None:
    chat = FakeChat("===LINKEDIN===\nli\n===X===\nhook\n---\nsecond\n")
    svc, _ = make(tmp_path, chat)
    drafts = await svc.draft("market risk", thread=True)
    assert drafts[1].thread
    assert "THREAD" in chat.prompts[0]


async def test_draft_that_cannot_fit_raises_before_anything_is_sent(tmp_path: Path) -> None:
    long = f"===LINKEDIN===\nli\n===X===\n{'a' * 400}\n"
    fit = FakeChat(*["a" * 400] * 3)  # the fit step is asked too and answers too long, three times
    svc, mg = make(tmp_path, FakeChat(long, long), fit)
    with pytest.raises(ValidationError, match="x:"):
        await svc.prepare()
    assert len(fit.prompts) == 3
    assert mg.posts == []


async def test_prepare_picks_then_drafts(tmp_path: Path) -> None:
    chat = FakeChat(REPLY)
    svc, mg = make(tmp_path, chat, topics=("only topic",))
    run = await svc.prepare()
    assert run.topic == "only topic"
    assert len(run.drafts) == 2
    assert not run.published
    assert mg.posts == []


async def test_trend_searches_the_web_then_drafts_about_the_finding(tmp_path: Path) -> None:
    research, writer = FakeChat("Rate cuts\n- the Fed cut 25bp"), FakeChat(REPLY)
    svc, _ = make(tmp_path, research, writer, topics=("market risk",))
    run = await svc.prepare(trend=True)
    assert run.trend == "Rate cuts\n- the Fed cut 25bp"
    assert "market risk" in research.prompts[0]
    assert "Rate cuts" in writer.prompts[0]
    assert "the Fed cut 25bp" in writer.prompts[0]
    assert getattr(svc.mg, "posts") == []  # noqa: B009


async def test_trend_sets_web_search_on_the_research_chat_only(tmp_path: Path) -> None:
    research, writer = FakeChat("subject"), FakeChat(REPLY)
    svc, _ = make(tmp_path, research, writer)
    await svc.prepare(trend=True)
    assert research.web_search is True  # type: ignore[attr-defined]
    assert not hasattr(writer, "web_search")


async def test_without_trend_there_is_no_search(tmp_path: Path) -> None:
    chat = FakeChat(REPLY)
    svc, _ = make(tmp_path, chat)
    assert (await svc.prepare()).trend is None


# -- publish ----------------------------------------------------------------------------------------------------


async def test_arun_publishes_one_post_per_platform(tmp_path: Path) -> None:
    svc, mg = make(tmp_path, FakeChat(REPLY), topics=("only topic",))
    run = await svc.arun()
    assert run.published
    assert [(p[0], p[1]) for p in mg.sent] == [("linkedin", "li 🚀"), ("x", "x 🔥")]
    assert run.topic == "only topic"


async def test_arun_confirmation_can_decline(tmp_path: Path) -> None:
    svc, mg = make(tmp_path, FakeChat(REPLY))
    run = await svc.arun(confirm=lambda _r: False)
    assert mg.posts == []
    assert not run.published
    assert not run.results


async def test_dry_run_sends_nothing_and_skips_confirmation(tmp_path: Path) -> None:
    asked: list[CommonTopicRun] = []
    svc, mg = make(tmp_path, FakeChat(REPLY))
    run = await svc.arun(dry_run=True, confirm=lambda r: asked.append(r) or True)
    assert asked == []
    assert all(p[2] for p in mg.posts)
    assert not run.published


async def test_total_failure_is_not_published(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path, common_topics=TOPICS), fail={"x", "linkedin"})  # type: ignore[arg-type]
    svc = CommonTopicPost(mg, chat_factory=Router(FakeChat(REPLY)))  # type: ignore[arg-type]
    run = await svc.arun()
    assert not run.published
    assert [r.ok for _, answers in run.results for r in answers] == [False, False]


async def test_one_failing_platform_does_not_stop_the_other(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path, common_topics=TOPICS), fail={"linkedin"})  # type: ignore[arg-type]
    svc = CommonTopicPost(mg, chat_factory=Router(FakeChat(REPLY)))  # type: ignore[arg-type]
    run = await svc.arun()
    assert run.published
    assert [p[0] for p in mg.sent] == ["linkedin", "x"]


# -- publishing helper ------------------------------------------------------------------------------------------


async def test_publish_drafts_sends_threads_as_a_chain(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path))  # type: ignore[arg-type]
    thread = Draft("x", None, "a\n---\nb", 1, 280, parts=("a", "b"))
    results = await publish_drafts(mg, [thread, Draft("linkedin", None, "li", 2, 3000)])  # type: ignore[arg-type]
    assert mg.sent_threads == [(("a", "b"), False)]
    assert [(d.platform, len(r)) for d, r in results] == [("x", 2), ("linkedin", 1)]


async def test_publish_drafts_flags_a_chain_that_stopped(tmp_path: Path) -> None:
    mg = StubMG(Settings(env={}, data_dir=tmp_path), fail={"x"})  # type: ignore[arg-type]
    thread = Draft("x", None, "a\n---\nb", 1, 280, parts=("a", "b"))
    [(_, answers)] = await publish_drafts(mg, [thread])  # type: ignore[arg-type]
    assert any("1 tweet(s) not sent" in (r.error or "") for r in answers)


class ImageMG:
    """Records what ``apost`` / ``apost_thread`` got, media included."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.posts: list[tuple[str, Any, str | None, bool]] = []
        self.threads: list[tuple[Any, str | None, bool]] = []

    async def apost(
        self, text: str, media: Any = None, *, to: list[str], alt: str | None = None, dry_run: bool = False
    ) -> Report:  # noqa: E501
        self.posts.append((to[0], media, alt, dry_run))
        return Report((PostResult(to[0], ok=True, id="1", dry_run=dry_run),))

    async def apost_thread(
        self, parts: tuple[str, ...], *, media: Any = None, alt: str | None = None, dry_run: bool = False
    ) -> list[Report]:  # noqa: E501
        self.threads.append((media, alt, dry_run))
        return [Report((PostResult("x", ok=True, id=str(i), dry_run=dry_run),)) for i, _ in enumerate(parts)]


async def test_publish_drafts_attaches_the_image_to_every_platform_language_and_thread(tmp_path: Path) -> None:
    mg = ImageMG(Settings(env={}, data_dir=tmp_path))
    pic = PostImage(tmp_path / "a.png", "alt text")
    drafts = [
        Draft("linkedin", "pt-BR", "li pt", 5, 3000),
        Draft("x", "pt-BR", "x pt", 4, 280),
        Draft("linkedin", "en-US", "li en", 5, 3000),
        Draft("x", "en-US", "a\n---\nb", 1, 280, parts=("a", "b")),
    ]
    await publish_drafts(mg, drafts, image=pic)  # type: ignore[arg-type]
    sent = [p for p in mg.posts if not p[3]]
    assert [(p[0], p[1], p[2]) for p in sent] == [
        ("linkedin", [pic.path], "alt text"),
        ("x", [pic.path], "alt text"),
        ("linkedin", [pic.path], "alt text"),
    ]  # noqa: E501
    assert [t for t in mg.threads if not t[2]] == [([pic.path], "alt text", False)]
    assert all(p[1] == [pic.path] for p in mg.posts)  # the pre-flight validation carries it too


async def test_make_image_asks_for_a_picture_of_the_first_post_without_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    async def fake(settings: object, prompt: str) -> Any:
        await asyncio.sleep(0)
        seen.append(prompt)
        return SimpleNamespace(path=tmp_path / "i.png", provider="p", model="m")

    monkeypatch.setattr("mediaguru.images.agenerate_image", fake)
    chats: list[FakeChat] = []

    def factory(_s: object) -> FakeChat:
        chats.append(FakeChat("A trading floor with analysts watching risk charts"))
        return chats[0]

    monkeypatch.setattr("mediaguru.pipelines.publishing.default_chat", factory)
    pic = await make_image(
        Settings(env={}, data_dir=tmp_path), [Draft("x", None, "Risk is   fun https://e.com/a", 1, 280)]
    )
    assert pic.path == tmp_path / "i.png"
    assert seen == ["A trading floor with analysts watching risk charts"]  # the crafted prompt, not the post
    assert "Risk is fun" in chats[0].prompts[0]
    assert "https://" not in chats[0].prompts[0]
    assert "business office" in chats[0].system  # the abstract topics are told to become scenes
    assert pic.alt == "Risk is fun"
    with pytest.raises(ValidationError):
        await make_image(Settings(env={}, data_dir=tmp_path), [])


async def test_arun_makes_one_image_for_the_run_unless_it_is_a_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[int] = []

    async def fake_make(settings: object, drafts: list[Draft]) -> PostImage:
        await asyncio.sleep(0)
        made.append(len(drafts))
        return PostImage(tmp_path / "i.png", "alt")

    monkeypatch.setattr("mediaguru.pipelines.common_topic.try_make_image", fake_make)
    mg = ImageMG(Settings(env={}, data_dir=tmp_path, common_topics=("risk",)))
    svc = CommonTopicPost(mg, chat_factory=Router(FakeChat(REPLY), FakeChat(REPLY)))  # type: ignore[arg-type]
    await svc.arun(dry_run=True, with_image=True)
    assert made == []
    await svc.arun(with_image=True)
    assert made == [2]  # one image for the run (LinkedIn + X), not one per post
    assert {p[1][0] for p in mg.posts[2:]} == {tmp_path / "i.png"}


async def test_try_make_image_is_none_when_off_and_when_the_image_cannot_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(settings: object, prompt: str) -> Any:
        await asyncio.sleep(0)
        raise RuntimeError("quota")

    monkeypatch.setattr("mediaguru.images.agenerate_image", broken)
    drafts = [Draft("x", None, "hello", 1, 280)]
    assert await try_make_image(Settings(env={}, data_dir=tmp_path), drafts) is None  # image = false
    with caplog.at_level("WARNING"):
        assert await try_make_image(Settings(env={}, data_dir=tmp_path, create_image=True), drafts) is None
    assert "posting without it: quota" in caplog.text


async def test_the_post_goes_out_without_an_image_that_cannot_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(settings: object, prompt: str) -> Any:
        await asyncio.sleep(0)
        raise ConfigError("no image backend")

    monkeypatch.setattr("mediaguru.images.agenerate_image", broken)
    mg = ImageMG(Settings(env={}, data_dir=tmp_path, common_topics=("risk",), create_image=True))
    svc = CommonTopicPost(mg, chat_factory=Router(FakeChat(REPLY), FakeChat(REPLY)))  # type: ignore[arg-type]
    run = await svc.arun(with_image=True)
    assert run.published
    assert [p[1] for p in mg.posts] == [None, None, None, None]  # validated, then sent: no media


async def test_make_image_falls_back_to_the_rules_prompt_when_the_llm_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    async def fake(settings: object, prompt: str) -> Any:
        await asyncio.sleep(0)
        seen.append(prompt)
        return SimpleNamespace(path=tmp_path / "i.png", provider="p", model="m")

    def no_llm(_s: object) -> None:
        raise ConfigError("no provider")

    monkeypatch.setattr("mediaguru.images.agenerate_image", fake)
    monkeypatch.setattr("mediaguru.pipelines.publishing.default_chat", no_llm)
    await make_image(Settings(env={}, data_dir=tmp_path), [Draft("x", None, "Risk is fun", 1, 280)])
    assert "Risk is fun" in seen[0]
    assert "business office" in seen[0]
