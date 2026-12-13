"""Tests for ``mediaguru.drafting`` (a scripted fake chat; no LLM, no network)."""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable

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


def chats(*made: FakeChat) -> Callable[[object], FakeChat]:
    """A chat factory that hands out the given chats in order: the author first, then one per fit request."""
    pending = iter(made)
    return lambda _settings: next(pending)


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
    fit = FakeChat("a" * 290, "a" * 290, "a" * 290)  # the shared fit step also fails: three attempts, all too long
    drafts = await DraftSession(Settings(env={}), chat_factory=chats(chat, fit)).adraft("risk")  # type: ignore[arg-type]
    assert len(chat.prompts) == 2  # exactly one retry by the author
    assert len(fit.prompts) == 3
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
    fit = FakeChat("a" * 300, "a" * 300, "a" * 300)  # the shared fit step fails too, for the long tweet only
    drafts = await DraftSession(Settings(env={}), chat_factory=chats(chat, fit)).adraft("risk", thread=True)  # type: ignore[arg-type]
    assert len(chat.prompts) == 2  # one shorten retry
    assert len(fit.prompts) == 3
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


# -- links ----------------------------------------------------------------------------------------------------

LINK = "https://example.com/a?b=1"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("no link here #tag", "no link here #tag"),
        (f"Read {LINK} now 🚀\n\n#risk #crypto", f"Read now 🚀\n\n{LINK}\n\n#risk #crypto"),
        (f"Read this: {LINK}.\nMore text. #a", f"Read this:.\nMore text.\n\n{LINK}\n\n#a"),
        (f"Body\n\n{LINK}\n\n#a #b", f"Body\n\n{LINK}\n\n#a #b"),  # already in place: unchanged
        (f"A {LINK} and B {LINK} and https://x.io/z", f"A and B and\n\n{LINK}\nhttps://x.io/z"),
        (f"(see {LINK})", f"(see)\n\n{LINK}"),
        (f"{LINK} first", f"first\n\n{LINK}"),
        (f"Body #a #b\n{LINK}", f"Body\n\n{LINK}\n\n#a #b"),  # link after the hashtags
    ],
)
def test_place_links(text: str, expected: str) -> None:
    assert drafting.place_links(text) == expected
    assert drafting.place_links(expected) == expected  # idempotent


async def test_drafts_put_links_before_hashtags_and_count_them() -> None:
    chat = FakeChat(f"===LINKEDIN===\nSee {LINK} today\n\n#a\n===X===\nHi {LINK} 🔥 #b\n")
    drafts = await session(chat).adraft("risk")
    assert drafts[0].text == f"See today\n\n{LINK}\n\n#a"
    assert drafts[1].text == f"Hi 🔥\n\n{LINK}\n\n#b"
    assert (
        drafts[1].length == 2 + 1 + 2 + 2 + 23 + 2 + 2
    )  # "Hi", space, emoji(2), blank line, URL(23), blank line, "#b"


async def test_thread_links_stay_inside_their_tweet() -> None:
    chat = FakeChat(f"===LINKEDIN===\nli\n===X===\nfirst {LINK} #a\n---\nsecond\n")
    x = (await session(chat).adraft("risk", thread=True))[1]
    assert x.parts == (f"first\n\n{LINK}\n\n#a", "second")


def test_system_prompt_tells_where_links_go() -> None:
    assert "link at the end" in build_system(Settings(env={}))


def test_place_links_drops_brackets_that_only_wrapped_the_link() -> None:
    assert drafting.place_links(f"Paper ({LINK}) is out") == f"Paper is out\n\n{LINK}"
    assert drafting.place_links(f"See [{LINK}].") == f"See.\n\n{LINK}"


# -- proofreader ------------------------------------------------------------------------------------------------


class Chats:
    """A chat factory handing out the scripted chats in creation order (author first, then the reviewers)."""

    def __init__(self, *chats: FakeChat) -> None:
        self.chats = list(chats)
        self.made: list[FakeChat] = []

    def __call__(self, _settings: object) -> FakeChat:
        chat = self.chats.pop(0)
        self.made.append(chat)
        return chat


class Boom(FakeChat):
    """A reviewer that cannot run."""

    async def achat(self, prompt: str) -> str:
        raise ConfigError("reviewer down")


def proof(*chats: FakeChat, **kw: object) -> tuple[DraftSession, Chats]:
    factory = Chats(*chats)
    return DraftSession(Settings(env={}, proofreader=True, **kw), chat_factory=factory), factory  # type: ignore[arg-type]


async def test_proofreader_is_off_by_default() -> None:
    author = FakeChat(reply())
    factory = Chats(author)
    await DraftSession(Settings(env={}), chat_factory=factory).adraft("risk")  # type: ignore[arg-type]
    assert len(factory.made) == 1
    assert len(author.prompts) == 1


async def test_review_then_revision_improves_the_drafts() -> None:
    author = FakeChat(reply("li v1", "x v1"), reply("li v2", "x v2"))
    li_reviewer, x_reviewer = FakeChat("1. Sharpe 3 is implausible."), FakeChat("1. Missing the sample period.")
    s, factory = proof(author, li_reviewer, x_reviewer)
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v2", "x v2"]
    assert "li v1" in li_reviewer.prompts[0]
    assert "x v1" in x_reviewer.prompts[0]
    assert "li v1" not in x_reviewer.prompts[0]
    assert len(factory.made) == 3
    revision = author.prompts[1]
    assert "Sharpe 3 is implausible" in revision
    assert "Missing the sample period" in revision
    assert "LinkedIn" in revision
    assert "Reply with exactly these blocks" in revision


async def test_the_reviewer_is_an_adversarial_editor_with_the_platform_brief_and_limit() -> None:
    li_reviewer, x_reviewer = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = proof(FakeChat(reply()), li_reviewer, x_reviewer, linkedin_prompt="LI BRIEF here.", x_prompt="X BRIEF here.")
    await s.adraft("risk")
    assert "associate editor" in li_reviewer.system
    assert "cynical risk manager" in li_reviewer.system
    assert "mathematical veracity" in li_reviewer.system
    assert "viability of any code" in li_reviewer.system
    assert "LI BRIEF here." in li_reviewer.system
    assert "X BRIEF here." not in li_reviewer.system
    assert "3000" in li_reviewer.system
    assert "X BRIEF here." in x_reviewer.system
    assert "LI BRIEF here." not in x_reviewer.system
    assert "280" in x_reviewer.system
    assert "NO ISSUES" in x_reviewer.system


async def test_a_custom_proofreader_prompt_replaces_the_persona_but_keeps_the_format_rules() -> None:
    li_reviewer, x_reviewer = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = proof(FakeChat(reply()), li_reviewer, x_reviewer, proofreader_prompt="You are a grumpy auditor.")
    await s.adraft("risk")
    assert "grumpy auditor" in li_reviewer.system
    assert "associate editor" not in li_reviewer.system
    assert "NO ISSUES" in li_reviewer.system
    assert "Do NOT rewrite" in li_reviewer.system


async def test_x_reviewer_uses_the_thread_prompt_in_thread_mode_and_sees_numbered_tweets() -> None:
    author = FakeChat("===LINKEDIN===\nli\n===X===\nhook\n---\nsecond\n")
    li_reviewer, x_reviewer = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = proof(author, li_reviewer, x_reviewer, x_prompt="SINGLE BRIEF", x_thread_prompt="THREAD BRIEF")
    await s.adraft("risk", thread=True)
    assert "THREAD BRIEF" in x_reviewer.system
    assert "SINGLE BRIEF" not in x_reviewer.system
    assert "[tweet 1] hook" in x_reviewer.prompts[0]
    assert "[tweet 2] second" in x_reviewer.prompts[0]


async def test_no_issues_means_no_revision() -> None:
    author = FakeChat(reply("li v1", "x v1"))
    s, _ = proof(author, FakeChat("NO ISSUES"), FakeChat("no issues."))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v1", "x v1"]
    assert len(author.prompts) == 1


async def test_only_the_platform_with_findings_is_passed_to_the_author() -> None:
    author = FakeChat(reply("li v1", "x v1"), reply("li v1", "x v2"))
    s, _ = proof(author, FakeChat("NO ISSUES"), FakeChat("1. x is wrong"))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v1", "x v2"]
    assert "x is wrong" in author.prompts[1]
    assert "Critique of the LinkedIn" not in author.prompts[1]


async def test_every_language_of_a_platform_is_reviewed_together() -> None:
    reply2 = "===LINKEDIN:pt-BR===\nli pt\n===X:pt-BR===\nx pt\n===LINKEDIN:en-US===\nli en\n===X:en-US===\nx en\n"
    li_reviewer, x_reviewer = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = proof(FakeChat(reply2), li_reviewer, x_reviewer, languages=("pt-BR", "en-US"))
    await s.adraft("risk")
    assert "li pt" in li_reviewer.prompts[0]
    assert "li en" in li_reviewer.prompts[0]
    assert "pt-BR" in li_reviewer.prompts[0]
    assert "x pt" not in li_reviewer.prompts[0]


async def test_an_unavailable_reviewer_is_skipped_and_the_other_still_counts() -> None:
    author = FakeChat(reply("li v1", "x v1"), reply("li v2", "x v1"))
    s, _ = proof(author, FakeChat("1. li problem"), Boom())
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v2", "x v1"]


async def test_when_no_reviewer_runs_the_first_drafts_stand() -> None:
    author = FakeChat(reply("li v1", "x v1"))
    s, _ = proof(author, Boom(), Boom())
    assert [d.text for d in await s.adraft("risk")] == ["li v1", "x v1"]
    assert len(author.prompts) == 1


async def test_an_unusable_revision_keeps_the_first_drafts_and_image_prompt() -> None:
    first = "===LINKEDIN===\nli v1\n===X===\nx v1\n===IMAGE===\nfirst image\n"
    author = FakeChat(first, "not in the format at all")
    s, _ = proof(author, FakeChat("1. bad"), FakeChat("NO ISSUES"), create_image=True)
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v1", "x v1"]
    assert s.image_prompt == "first image"


async def test_a_revision_that_breaks_the_limit_is_discarded_when_the_first_drafts_fit() -> None:
    long = "a" * 400
    author = FakeChat(reply("li v1", "x v1"), reply("li v2", long), reply("li v2", long))
    s, _ = proof(author, FakeChat("NO ISSUES"), FakeChat("1. bad"))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v1", "x v1"]
    assert all(d.ok for d in drafts)


async def test_a_revision_that_is_too_long_gets_the_usual_shorten_request() -> None:
    author = FakeChat(reply("li v1", "x v1"), reply("li v2", "a" * 400), reply("li v2", "x short"))
    s, _ = proof(author, FakeChat("NO ISSUES"), FakeChat("1. bad"))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li v2", "x short"]
    assert "over their limit" in author.prompts[2]


async def test_the_revision_may_update_the_image_prompt() -> None:
    author = FakeChat(
        "===LINKEDIN===\nli\n===X===\nx\n===IMAGE===\nold\n", "===LINKEDIN===\nli2\n===X===\nx2\n===IMAGE===\nnew\n"
    )
    s, _ = proof(author, FakeChat("1. bad"), FakeChat("NO ISSUES"), create_image=True)
    await s.adraft("risk")
    assert s.image_prompt == "new"


# -- translation reviewer ---------------------------------------------------------------------------------------

LANGS = ("pt-BR", "en-US")


def two_languages(li_pt: str = "li pt", x_pt: str = "x pt", li_en: str = "li en", x_en: str = "x en") -> str:
    return reply(li_pt, x_pt, "pt-BR") + reply(li_en, x_en, "en-US")


def translate(*chats: FakeChat, **kw: object) -> tuple[DraftSession, Chats]:
    factory = Chats(*chats)
    settings = Settings(env={}, translator=True, languages=LANGS, **kw)  # type: ignore[arg-type]
    return DraftSession(settings, chat_factory=factory), factory  # type: ignore[arg-type]


async def test_translator_is_off_by_default() -> None:
    author = FakeChat(two_languages())
    factory = Chats(author)
    await DraftSession(Settings(env={}, languages=LANGS), chat_factory=factory).adraft("risk")  # type: ignore[arg-type]
    assert len(factory.made) == 1


async def test_translator_needs_two_languages() -> None:
    author = FakeChat(reply(lang="pt-BR"))
    factory = Chats(author)
    await DraftSession(Settings(env={}, translator=True, languages=("pt-BR",)), chat_factory=factory).adraft("risk")  # type: ignore[arg-type]
    assert len(factory.made) == 1


async def test_translation_review_then_revision_improves_the_localized_posts() -> None:
    author = FakeChat(two_languages(), two_languages(li_en="li en v2"))
    li_rev, x_rev = FakeChat("1. calque in 'li en'"), FakeChat("NO ISSUES")
    s, factory = translate(author, li_rev, x_rev)
    drafts = await s.adraft("risk")
    assert [(d.platform, d.language, d.text) for d in drafts] == [
        ("linkedin", "pt-BR", "li pt"),
        ("x", "pt-BR", "x pt"),
        ("linkedin", "en-US", "li en v2"),
        ("x", "en-US", "x en"),
    ]
    assert len(factory.made) == 3
    assert "Original (pt-BR) [5 of 3000 characters]:\nli pt" in li_rev.prompts[0]
    assert "Version to review (en-US) [5 of 3000 characters]:\nli en" in li_rev.prompts[0]
    assert "x en" not in li_rev.prompts[0]
    revision = author.prompts[1]
    assert "calque in 'li en'" in revision
    assert "en-US" in revision
    assert "Reply with exactly these blocks" in revision


async def test_the_translation_reviewer_gets_the_persona_languages_platform_and_format() -> None:
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = translate(FakeChat(two_languages()), li_rev, x_rev)
    await s.adraft("risk")
    assert "adapter of translations" in li_rev.system
    assert "overfitting" in li_rev.system
    assert "target language is en-US" in li_rev.system
    assert "original language is pt-BR" in li_rev.system
    assert "LinkedIn" in li_rev.system
    assert "3000" in li_rev.system
    assert "280" in x_rev.system
    assert "NO ISSUES" in li_rev.system
    assert "Do NOT rewrite" in li_rev.system


async def test_a_custom_translator_prompt_replaces_the_persona_but_keeps_the_format_rules() -> None:
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = translate(FakeChat(two_languages()), li_rev, x_rev, translator_prompt="You are a grumpy linguist.")
    await s.adraft("risk")
    assert "grumpy linguist" in li_rev.system
    assert "adapter of translations" not in li_rev.system
    assert "Do NOT rewrite" in li_rev.system


@pytest.mark.parametrize("custom", [None, "You are a grumpy linguist."])
async def test_the_translator_system_always_states_the_limits_by_code(custom: str | None) -> None:
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    kw = {"translator_prompt": custom} if custom else {}
    s, _ = translate(FakeChat(two_languages()), li_rev, x_rev, **kw)
    await s.adraft("risk")
    assert "HARD LIMIT" in li_rev.system
    assert "3000 characters" in li_rev.system
    assert "emoji" not in li_rev.system
    assert "URL" not in li_rev.system
    assert "tweet" not in li_rev.system
    assert "within the limit" in li_rev.system
    assert "HARD LIMIT" in x_rev.system
    assert "280 characters" in x_rev.system
    assert "emoji counts as 2" in x_rev.system
    assert "URL as 23" in x_rev.system
    assert "within the limit" in x_rev.system
    assert "EACH tweet" not in x_rev.system


async def test_the_translator_system_applies_the_x_limit_to_each_tweet_of_a_thread() -> None:
    thread = (
        "===LINKEDIN:pt-BR===\nli pt\n===X:pt-BR===\nhook pt\n---\nsecond pt\n"
        "===LINKEDIN:en-US===\nli en\n===X:en-US===\nhook en\n---\nsecond en\n"
    )
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = translate(FakeChat(thread), li_rev, x_rev, translator_prompt="You are a grumpy linguist.")
    await s.adraft("risk", thread=True)
    assert "EACH tweet" in x_rev.system
    assert "EACH tweet" not in li_rev.system
    assert "[9 of 280 characters]" in x_rev.prompts[0]


async def test_the_translation_reviewer_is_told_the_current_length_of_both_versions() -> None:
    author = FakeChat(two_languages(x_pt="x 🚀 pt", x_en="x en"))
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = translate(author, li_rev, x_rev)
    await s.adraft("risk")
    assert "Original (pt-BR) [7 of 280 characters]:\nx 🚀 pt" in x_rev.prompts[0]
    assert "Version to review (en-US) [4 of 280 characters]:\nx en" in x_rev.prompts[0]


async def test_the_translation_revision_names_the_limits_of_the_involved_platforms() -> None:
    author = FakeChat(two_languages(), two_languages(li_en="li en v2"))
    s, _ = translate(author, FakeChat("1. calque"), FakeChat("NO ISSUES"))
    await s.adraft("risk")
    revision = author.prompts[1]
    assert "LinkedIn 3000 characters" in revision
    assert "X 280" not in revision
    assert "exceed" in revision


async def test_the_translation_revision_names_the_x_counting_and_the_per_tweet_limit() -> None:
    thread = (
        "===LINKEDIN:pt-BR===\nli pt\n===X:pt-BR===\nhook pt\n---\nsecond pt\n"
        "===LINKEDIN:en-US===\nli en\n===X:en-US===\nhook en\n---\nsecond en\n"
    )
    author = FakeChat(thread, thread)
    s, _ = translate(author, FakeChat("NO ISSUES"), FakeChat("1. calque"))
    await s.adraft("risk", thread=True)
    revision = author.prompts[1]
    assert "X 280 characters" in revision
    assert "LinkedIn 3000" not in revision
    assert "emoji counts 2" in revision
    assert "URL 23" in revision
    assert "every tweet" in revision


async def test_translation_with_no_issues_means_no_revision() -> None:
    author = FakeChat(two_languages())
    s, _ = translate(author, FakeChat("NO ISSUES"), FakeChat("no issues."))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li pt", "x pt", "li en", "x en"]
    assert len(author.prompts) == 1


async def test_an_unavailable_translation_reviewer_is_skipped_and_the_other_still_counts() -> None:
    author = FakeChat(two_languages(), two_languages(x_en="x en v2"))
    s, _ = translate(author, Boom(), FakeChat("1. x en is literal"))
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li pt", "x pt", "li en", "x en v2"]


async def test_when_no_translation_reviewer_runs_the_drafts_stand() -> None:
    author = FakeChat(two_languages())
    s, _ = translate(author, Boom(), Boom())
    assert [d.text for d in await s.adraft("risk")] == ["li pt", "x pt", "li en", "x en"]
    assert len(author.prompts) == 1


async def test_an_unusable_translation_revision_keeps_the_drafts() -> None:
    author = FakeChat(two_languages(), "not in the format at all")
    s, _ = translate(author, FakeChat("1. bad"), FakeChat("NO ISSUES"))
    assert [d.text for d in await s.adraft("risk")] == ["li pt", "x pt", "li en", "x en"]


async def test_translation_review_runs_after_the_proofreader() -> None:
    author = FakeChat(two_languages(), two_languages(x_pt="x pt v2"), two_languages(x_pt="x pt v2", li_en="li en v3"))
    li_proof, x_proof = FakeChat("NO ISSUES"), FakeChat("1. x pt is wrong")
    li_tr, x_tr = FakeChat("1. li en is literal"), FakeChat("NO ISSUES")
    s, factory = translate(author, li_proof, x_proof, li_tr, x_tr, proofreader=True)
    drafts = await s.adraft("risk")
    assert [d.text for d in drafts] == ["li pt", "x pt v2", "li en v3", "x en"]
    assert "x pt v2" in li_tr.prompts[0] or "li pt" in li_tr.prompts[0]
    assert len(factory.made) == 5


async def test_a_thread_is_shown_to_the_translation_reviewer_as_numbered_tweets() -> None:
    thread = (
        "===LINKEDIN:pt-BR===\nli pt\n===X:pt-BR===\nhook pt\n---\nsecond pt\n"
        "===LINKEDIN:en-US===\nli en\n===X:en-US===\nhook en\n---\nsecond en\n"
    )
    li_rev, x_rev = FakeChat("NO ISSUES"), FakeChat("NO ISSUES")
    s, _ = translate(FakeChat(thread), li_rev, x_rev)
    await s.adraft("risk", thread=True)
    assert "[tweet 1] hook pt" in x_rev.prompts[0]
    assert "[tweet 2] second en" in x_rev.prompts[0]
