"""Tests for ``mediaguru.drafting`` (a scripted fake chat; no LLM, no network)."""

from __future__ import annotations

import dataclasses
import sys

import pytest

from mediaguru import drafting
from mediaguru.config import Settings
from mediaguru.drafting import DraftSession, build_system, ensure_valid, parse_reply
from mediaguru.errors import ConfigError, ValidationError


class FakeChat:
    """Replies with the scripted texts in order and records what it was asked."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.system = ""

    def set_system_message(self, text: str) -> None:
        self.system = text

    async def achat(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0)


def reply(li: str = "LinkedIn 🚀", x: str = "X 🔥", lang: str | None = None) -> str:
    tag = f":{lang}" if lang else ""
    return f"===LINKEDIN{tag}===\n{li}\n===X{tag}===\n{x}\n"


def session(chat: FakeChat, **kw: object) -> DraftSession:
    return DraftSession(Settings(env={}, **kw), chat_factory=lambda _s: chat)  # type: ignore[arg-type]


# -- system prompt ---------------------------------------------------------------------------------------------


def test_default_prompts_and_limits() -> None:
    text = build_system(Settings(env={}))
    assert "LinkedIn" in text
    assert "3000" in text
    assert "280" in text
    assert "emoji" in text.lower()


def test_system_prompt_keeps_limits_with_custom_prompt() -> None:
    text = build_system(
        Settings(env={}, linkedin_prompt="Write 10000 characters.", x_prompt="Be witty.", x_tier="premium")
    )
    assert "Write 10000 characters." in text
    assert "Be witty." in text
    assert "3000" in text
    assert "25000" in text


def test_localization_instruction_names_each_language() -> None:
    text = build_system(Settings(env={}, languages=("pt-BR", "en-US", "es-MX")))
    assert "pt-BR" in text
    assert "en-US" in text
    assert "es-MX" in text
    assert "native" in text
    assert "===LINKEDIN:pt-BR===" in text


# -- parsing ---------------------------------------------------------------------------------------------------


def test_parse_with_languages() -> None:
    raw = reply("a", "b", "pt-BR") + reply("c", "d", "en-US")
    got = parse_reply(raw, ["linkedin", "x"], ["pt-BR", "en-US"])
    assert got == [
        ("linkedin", "pt-BR", "a"),
        ("x", "pt-BR", "b"),
        ("linkedin", "en-US", "c"),
        ("x", "en-US", "d"),
    ]


def test_parse_without_languages_and_preamble_ignored() -> None:
    got = parse_reply("Sure! Here you go:\n" + reply("a", "b"), ["linkedin", "x"], [])
    assert got == [("linkedin", None, "a"), ("x", None, "b")]


def test_parse_missing_marker_raises() -> None:
    with pytest.raises(ValidationError, match="X"):
        parse_reply("===LINKEDIN===\nonly\n", ["linkedin", "x"], [])


def test_parse_duplicate_marker_raises() -> None:
    with pytest.raises(ValidationError, match="twice"):
        parse_reply(reply() + reply(), ["linkedin", "x"], [])


def test_parse_empty_text_raises() -> None:
    with pytest.raises(ValidationError, match="empty"):
        parse_reply("===LINKEDIN===\n\n===X===\nb\n", ["linkedin", "x"], [])


# -- drafting --------------------------------------------------------------------------------------------------


async def test_draft_lengths_and_limits() -> None:
    chat = FakeChat(reply("hello", "🚀🚀"))
    drafts = await session(chat).adraft("market risk")
    assert [(d.platform, d.language, d.text, d.length, d.limit, d.ok) for d in drafts] == [
        ("linkedin", None, "hello", 5, 3000, True),
        ("x", None, "🚀🚀", 4, 280, True),  # emoji weigh 2 on X
    ]
    assert chat.system.startswith("You")
    assert "market risk" in chat.prompts[0]


async def test_languages_in_user_prompt_and_four_posts() -> None:
    chat = FakeChat(reply("a", "b", "pt-BR") + reply("c", "d", "en-US"))
    drafts = await session(chat, languages=("pt-BR", "en-US")).adraft("risk")
    assert [(d.platform, d.language) for d in drafts] == [
        ("linkedin", "pt-BR"),
        ("x", "pt-BR"),
        ("linkedin", "en-US"),
        ("x", "en-US"),
    ]
    assert "pt-BR" in chat.prompts[0]


async def test_over_limit_triggers_one_retry_and_recovers() -> None:
    chat = FakeChat(reply("ok", "a" * 300), reply("ok", "short"))
    drafts = await session(chat).adraft("risk")
    assert len(chat.prompts) == 2
    assert "x" in chat.prompts[1]
    assert "300" in chat.prompts[1]
    assert all(d.ok for d in drafts)
    assert drafts[1].text == "short"


async def test_still_over_limit_is_flagged_not_truncated() -> None:
    chat = FakeChat(reply("ok", "a" * 300), reply("ok", "a" * 290))
    drafts = await session(chat).adraft("risk")
    assert len(chat.prompts) == 2  # exactly one retry
    bad = drafts[1]
    assert bad.text == "a" * 290
    assert not bad.ok
    assert bad.problems
    with pytest.raises(ValidationError, match="x"):
        ensure_valid(drafts)


async def test_ensure_valid_returns_drafts_when_ok() -> None:
    drafts = await session(FakeChat(reply())).adraft("risk")
    assert ensure_valid(drafts) == drafts


async def test_premium_tier_allows_long_x() -> None:
    chat = FakeChat(reply("ok", "a" * 1000))
    drafts = await session(chat, x_tier="premium").adraft("risk")
    assert len(chat.prompts) == 1
    assert drafts[1].ok
    assert drafts[1].limit == 25000


async def test_session_keeps_chat_between_turns() -> None:
    chat = FakeChat(reply("a", "b"), reply("c", "d"))
    s = session(chat)
    await s.adraft("first")
    drafts = await s.adraft("make it shorter")
    assert chat.prompts[1].startswith("make it shorter")
    assert drafts[0].text == "c"


async def test_empty_instruction_raises() -> None:
    with pytest.raises(ValidationError, match="instruction"):
        await session(FakeChat()).adraft("   ")


def test_sync_draft() -> None:
    got = drafting.draft(Settings(env={}), "risk", chat_factory=lambda _s: FakeChat(reply()))
    assert [d.platform for d in got] == ["linkedin", "x"]


def test_only_configured_platforms() -> None:
    chat = FakeChat("===X===\nhey\n")
    got = drafting.draft(Settings(env={}, platforms=("x",)), "risk", chat_factory=lambda _s: chat)
    assert [d.platform for d in got] == ["x"]


def test_draft_to_dict() -> None:
    d = drafting.Draft("x", "pt-BR", "oi", 2, 280)
    assert d.to_dict() == {
        "platform": "x",
        "language": "pt-BR",
        "text": "oi",
        "length": 2,
        "limit": 280,
        "ok": True,
        "problems": [],
        "parts": [],
    }
    assert dataclasses.replace(d, problems=("bad",)).ok is False


# -- LLM setup -------------------------------------------------------------------------------------------------


def test_default_chat_without_pyllmrouter_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pyllmrouter", None)
    with pytest.raises(ConfigError, match=r"mediaguru\[llm\]"):
        drafting.default_chat(Settings(env={}))


def test_default_chat_uses_provider_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    seen: dict[str, object] = {}
    fake = types.ModuleType("pyllmrouter")
    fake.create_chat = lambda provider, model: seen.update(provider=provider, model=model) or "chat"  # type: ignore[attr-defined]
    fake.LLMError = type("LLMError", (Exception,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyllmrouter", fake)
    assert drafting.default_chat(Settings(env={}, llm_provider="ollama", llm_model="m")) == "chat"
    assert seen == {"provider": "ollama", "model": "m"}


def test_default_chat_llm_error_becomes_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    fake = types.ModuleType("pyllmrouter")

    class LLMError(Exception):
        pass

    def boom(provider: object, model: object) -> None:
        raise LLMError("no provider available")

    fake.create_chat = boom  # type: ignore[attr-defined]
    fake.LLMError = LLMError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyllmrouter", fake)
    with pytest.raises(ConfigError, match="no provider available"):
        drafting.default_chat(Settings(env={}))


async def test_llm_failure_during_a_turn_becomes_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a provider that is detected but unusable (e.g. Codex not signed in) fails at chat time."""
    import types

    fake = types.ModuleType("pyllmrouter")

    class LLMError(Exception):
        pass

    fake.LLMError = LLMError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyllmrouter", fake)

    class Broken(FakeChat):
        async def achat(self, prompt: str) -> str:
            raise LLMError("Codex CLI is not authenticated")

    with pytest.raises(ConfigError, match="Codex CLI is not authenticated"):
        await session(Broken()).adraft("risk")


# -- image prompt ----------------------------------------------------------------------------------------------


def with_image(text: str = "a lighthouse at dawn, watercolor, no text") -> str:
    return reply("li", "x") + f"===IMAGE===\n{text}\n"


def test_image_block_is_requested_only_when_enabled() -> None:
    assert "===IMAGE===" not in build_system(Settings(env={}))
    on = Settings(env={}, create_image=True)
    assert "===IMAGE===" in build_system(on)
    assert "no text" in build_system(on).lower()


def test_parse_image_prompt_and_posts_unaffected() -> None:
    raw = with_image()
    assert drafting.parse_image_prompt(raw) == "a lighthouse at dawn, watercolor, no text"
    assert parse_reply(raw, ["linkedin", "x"], []) == [("linkedin", None, "li"), ("x", None, "x")]  # no leak


def test_parse_image_prompt_absent_or_empty() -> None:
    assert drafting.parse_image_prompt(reply()) is None
    assert drafting.parse_image_prompt(reply() + "===IMAGE===\n\n") is None


async def test_session_exposes_image_prompt_each_turn() -> None:
    chat = FakeChat(with_image("first"), reply("a", "b"))
    s = session(chat, create_image=True)
    assert s.image_prompt is None
    await s.adraft("risk")
    assert s.image_prompt == "first"
    assert "===IMAGE===" in chat.prompts[0]
    await s.adraft("shorter")
    assert s.image_prompt is None  # a reply without the block clears it


async def test_image_prompt_survives_the_shorten_retry() -> None:
    chat = FakeChat(reply("ok", "a" * 300) + "===IMAGE===\nold\n", with_image("new"))
    s = session(chat, create_image=True)
    await s.adraft("risk")
    assert s.image_prompt == "new"


# -- threads ---------------------------------------------------------------------------------------------------

THREAD_REPLY = "===LINKEDIN===\nli\n===X===\nhook 🔥\n---\nsecond idea\n\n---\nlast one 🚀\n"


def test_split_tweets_drops_empty_pieces() -> None:
    assert drafting.split_tweets("a\n---\n\n----\n b \n---") == ("a", "b")


async def test_thread_turn_uses_the_thread_prompt_and_splits_tweets() -> None:
    chat = FakeChat(THREAD_REPLY)
    drafts = await session(chat, x_thread_prompt="Tell a story.").adraft("risk", thread=True)
    assert "THREAD" in chat.prompts[0]
    assert "Tell a story." in chat.prompts[0]
    assert drafts[0].parts == ()
    x = drafts[1]
    assert x.thread
    assert x.parts == ("hook 🔥", "second idea", "last one 🚀")
    assert x.ok
    assert x.to_dict()["parts"] == ["hook 🔥", "second idea", "last one 🚀"]


async def test_thread_default_prompt_and_regular_turn_after_a_thread() -> None:
    chat = FakeChat(THREAD_REPLY, reply())
    s = session(chat)
    await s.adraft("risk", thread=True)
    assert drafting.DEFAULT_X_THREAD_PROMPT in chat.prompts[0]
    drafts = await s.adraft("now a single post")
    assert "single post, not a thread" in chat.prompts[1]
    assert not drafts[1].thread


async def test_regular_turn_never_mentions_the_thread_prompt() -> None:
    chat = FakeChat(reply())
    await session(chat, x_thread_prompt="Tell a story.").adraft("risk")
    assert "Tell a story." not in chat.system + chat.prompts[0]


async def test_thread_tweets_are_checked_one_by_one() -> None:
    chat = FakeChat(
        f"===LINKEDIN===\nli\n===X===\nok\n---\n{'a' * 300}\n", f"===LINKEDIN===\nli\n===X===\nok\n---\n{'a' * 300}\n"
    )
    drafts = await session(chat).adraft("risk", thread=True)
    assert len(chat.prompts) == 2  # one shorten retry
    assert drafts[1].problems
    assert drafts[1].problems[0].startswith("tweet 2:")
    assert drafts[1].length > 280


async def test_thread_with_a_single_tweet_is_flagged() -> None:
    chat = FakeChat(reply(), reply())
    drafts = await session(chat).adraft("risk", thread=True)
    assert any("at least 2 tweets" in p for p in drafts[1].problems)


async def test_thread_is_ignored_without_x() -> None:
    chat = FakeChat("===LINKEDIN===\nli\n")
    drafts = await session(chat, platforms=("linkedin",)).adraft("risk", thread=True)
    assert [d.thread for d in drafts] == [False]
    assert "THREAD" not in chat.prompts[0]


def test_one_shot_draft_accepts_thread() -> None:
    drafts = drafting.draft(Settings(env={}), "risk", lambda _s: FakeChat(THREAD_REPLY), thread=True)
    assert drafts[1].thread
