"""Tests for ``DraftSession.remeasure`` and ``DraftSession.areview`` (scripted fake chat; no LLM, no network)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaguru.config import Settings
from mediaguru.drafting import Draft, DraftSession
from mediaguru.errors import ValidationError
from tests.pipelines.test_arxiv import FakeChat, Router


def make(tmp_path: Path, *chats: FakeChat) -> DraftSession:
    settings = Settings(env={}, data_dir=tmp_path, platforms=("linkedin", "x"), languages=())
    return DraftSession(settings, Router(*chats))


def saved(platform: str, text: str, *, parts: tuple[str, ...] = ()) -> Draft:
    return Draft(platform, None, text, len(text), 3000 if platform == "linkedin" else 280, (), parts)


def pair(li: str = "li text", x: str = "x text") -> list[Draft]:
    return [saved("linkedin", li), saved("x", x)]


def test_remeasure_moves_link_to_end(tmp_path: Path) -> None:
    [got] = make(tmp_path).remeasure([saved("linkedin", "see https://a.io now #t")])
    assert got.text == "see now\n\nhttps://a.io\n\n#t"
    assert got.length == len(got.text)
    assert got.problems == ()


def test_remeasure_flags_over_limit(tmp_path: Path) -> None:
    [got] = make(tmp_path).remeasure([saved("linkedin", "a" * 3001)])
    assert got.problems
    assert got.length == 3001


def test_remeasure_keeps_thread(tmp_path: Path) -> None:
    [got] = make(tmp_path).remeasure([saved("x", "a\n---\nb", parts=("a", "b"))])
    assert got.thread
    assert got.parts == ("a", "b")
    assert got.problems == ()


async def test_areview_no_issues_returns_remeasured(tmp_path: Path) -> None:
    chat = FakeChat("NO ISSUES")
    got = await make(tmp_path, chat).areview(pair())
    assert got.verdict == "no_issues"
    assert [d.text for d in got.drafts] == ["li text", "x text"]
    assert len(chat.prompts) == 1


async def test_areview_returns_fixed_blocks(tmp_path: Path) -> None:
    chat = FakeChat("===LINKEDIN===\nfixed li\n===X===\nfixed x\n")
    got = await make(tmp_path, chat).areview(pair())
    assert got.verdict == "fixed"
    assert [d.text for d in got.drafts] == ["fixed li", "fixed x"]


async def test_areview_prompt_lists_posts_and_problems(tmp_path: Path) -> None:
    chat = FakeChat("NO ISSUES")
    await make(tmp_path, chat).areview([saved("linkedin", "a" * 3001), saved("x", "x text")])
    prompt = chat.prompts[0]
    assert "===LINKEDIN===" in prompt
    assert "a" * 3001 in prompt
    assert "x text" in prompt
    [bad] = make(tmp_path).remeasure([saved("linkedin", "a" * 3001)])
    assert "Known problems" in prompt
    assert bad.problems[0] in prompt


async def test_areview_discards_fix_that_does_not_fit_without_a_retry(tmp_path: Path) -> None:
    chat = FakeChat(f"===LINKEDIN===\n{'a' * 3001}\n===X===\nx fixed\n")  # a second turn would raise IndexError
    session = make(tmp_path, chat)
    got = await session.areview(pair())
    assert got.verdict == "discarded"
    assert [d.text for d in got.drafts] == ["li text", "x text"]
    assert all(d.ok for d in got.drafts)
    assert len(chat.prompts) == 1
    assert session.image_prompt is None


@pytest.mark.parametrize("reply", ["", "  \n "])
async def test_areview_empty_reply_is_an_error_not_no_issues(tmp_path: Path, reply: str) -> None:
    with pytest.raises(ValidationError, match="empty model reply"):
        await make(tmp_path, FakeChat(reply)).areview(pair())


LINKED = pair(li="paper https://example.com/paper", x="read https://x.io/a")


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        ("===LINKEDIN===\nthe paper\n===X===\nread https://x.io/a\n", "LinkedIn link dropped"),
        ("===LINKEDIN===\npaper https://example.org/p\n===X===\nread https://x.io/a\n", "link altered"),
        (
            "===LINKEDIN===\npaper https://example.com/paper https://evil.io\n===X===\nread https://x.io/a\n",
            "link added",
        ),
        ("===LINKEDIN===\npaper https://x.io/a\n===X===\nread https://example.com/paper\n", "links swapped"),
    ],
)
async def test_areview_discards_a_fix_that_changes_the_links(tmp_path: Path, reply: str, why: str) -> None:
    got = await make(tmp_path, FakeChat(reply)).areview(LINKED)
    assert got.verdict == "discarded", why
    assert [d.text for d in got.drafts] == ["paper\n\nhttps://example.com/paper", "read\n\nhttps://x.io/a"]


async def test_areview_keeps_a_fix_that_only_moves_or_punctuates_its_links(tmp_path: Path) -> None:
    reply = "===LINKEDIN===\nsee https://example.com/paper.\nnew words\n===X===\n(https://x.io/a) better\n"
    got = await make(tmp_path, FakeChat(reply)).areview(LINKED)
    assert got.verdict == "fixed"
    assert got.drafts[0].text.endswith("https://example.com/paper")


async def test_areview_discards_a_single_x_post_turned_into_a_thread(tmp_path: Path) -> None:
    got = await make(tmp_path, FakeChat("===LINKEDIN===\nli text\n===X===\na\n---\nb\n")).areview(pair())
    assert got.verdict == "discarded"
    assert [d.text for d in got.drafts] == ["li text", "x text"]


async def test_areview_prompt_asks_for_blocks_only_on_change_then_no_issues(tmp_path: Path) -> None:
    chat = FakeChat("NO ISSUES")
    await make(tmp_path, chat).areview(pair())
    prompt = chat.prompts[0]
    blocks = prompt.index("If you change anything, reply with exactly these blocks: ===LINKEDIN===, ===X===.")
    assert "Reply with exactly these blocks" not in prompt  # no unconditional order
    assert prompt.index("Otherwise reply with exactly: NO ISSUES", blocks) > blocks


async def test_areview_missing_block_raises(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="missing the X post"):
        await make(tmp_path, FakeChat("===LINKEDIN===\nonly li\n")).areview(pair())


async def test_areview_empty_block_raises(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="empty LINKEDIN"):
        await make(tmp_path, FakeChat("===LINKEDIN===\n===X===\nx\n")).areview(pair())


async def test_areview_sparse_post_asks_for_and_parses_only_its_own_slots(tmp_path: Path) -> None:
    settings = Settings(env={}, data_dir=tmp_path, platforms=("linkedin", "x"), languages=("pt-BR", "en-US"))
    chat = FakeChat("===LINKEDIN:pt-BR===\nli pt fixed\n===X:en-US===\nx en fixed\n")
    drafts = [
        Draft("linkedin", "pt-BR", "li pt", 5, 3000, ()),
        Draft("x", "en-US", "x en", 4, 280, ()),
    ]
    got = await DraftSession(settings, Router(chat)).areview(drafts)
    assert got.verdict == "fixed"
    assert [(d.platform, d.language, d.text) for d in got.drafts] == [
        ("linkedin", "pt-BR", "li pt fixed"),
        ("x", "en-US", "x en fixed"),
    ]
    prompt = chat.prompts[0]
    assert "reply with exactly these blocks: ===LINKEDIN:pt-BR===, ===X:en-US===." in prompt
    assert "===X:pt-BR===" not in prompt
    assert "===LINKEDIN:en-US===" not in prompt


async def test_areview_garbage_raises_validation_error(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        await make(tmp_path, FakeChat("nope")).areview(pair())


async def test_areview_leaves_image_prompt_untouched(tmp_path: Path) -> None:
    chat = FakeChat("===LINKEDIN===\nfixed li\n===X===\nfixed x\n===IMAGE===\nnew image\n")
    session = make(tmp_path, chat)
    session.image_prompt = "keep me"
    await session.areview(pair())
    assert session.image_prompt == "keep me"
