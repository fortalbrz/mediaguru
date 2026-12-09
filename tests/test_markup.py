"""Markup conversion and thread splitting (pure functions)."""

from __future__ import annotations

import pytest

from mediaguru.errors import ValidationError
from mediaguru.markup import format_text, split_thread, style_text


def fmt(text: str, platform: str = "x") -> str:
    return format_text(text, platform=platform)


def test_bold_italic_code_use_math_alphanumerics() -> None:
    assert fmt("**Hi 9**") == "\U0001d407\U0001d422 \U0001d7d7"
    assert fmt("*ab*") == "\U0001d44e\U0001d44f"
    assert fmt("_ab_") == fmt("*ab*")
    assert fmt("***ab***") == "\U0001d482\U0001d483"
    assert fmt("`a1`") == "\U0001d68a\U0001d7f7"


def test_italic_h_uses_planck_hole() -> None:
    assert fmt("*h*") == "\u210e"


def test_non_ascii_passes_through() -> None:
    assert fmt("**café 中\U0001f600**") == "\U0001d41c\U0001d41a\U0001d41fé 中\U0001f600"


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_urls_hashtags_mentions_untouched(platform: str) -> None:
    src = "**Hello** #AI @bob_1 https://example.com/a_b*c_d?q=1 and **#Tag @who https://x.co/_a_**"
    out = fmt(src, platform)
    for keep in ("#AI", "@bob_1", "https://example.com/a_b*c_d?q=1", "#Tag", "@who", "https://x.co/_a_"):
        assert keep in out
    assert out.startswith("\U0001d407")


def test_snake_case_and_math_stars_are_not_italic() -> None:
    assert fmt("use snake_case_name and 2 * 3 * 4") == "use snake_case_name and 2 * 3 * 4"


def test_code_span_is_literal() -> None:
    out = fmt("`**x**`")
    assert out == style_text("**x**", "mono")


def test_bullets_headings_links() -> None:
    out = fmt("# Title\n- one\n* two\n  + three\n[docs](https://e.co/d)")
    lines = out.splitlines()
    assert lines[0] == style_text("Title", "bold")
    assert lines[1:4] == ["• one", "• two", "  • three"]
    assert lines[4] == "docs (https://e.co/d)"


def test_unmatched_markers_stay() -> None:
    assert fmt("**open and *star") == "**open and *star"


def test_unknown_platform_and_style() -> None:
    with pytest.raises(ValidationError):
        format_text("a", platform="mastodon")
    with pytest.raises(ValidationError):
        style_text("a", "wingdings")


def test_private_use_characters_in_input_survive() -> None:
    assert fmt("ab") == "ab"


# ---------------------------------------------------------------- split_thread


def test_short_text_single_post_without_counter() -> None:
    assert split_thread("  hello  ") == ["hello"]
    assert split_thread("   ") == []


def _check(chunks: list[str], limit: int, length=len) -> None:
    n = len(chunks)
    for i, c in enumerate(chunks, 1):
        assert length(c) <= limit
        assert c.endswith(f" ({i}/{n})")


def test_splits_on_paragraphs() -> None:
    text = "\n\n".join(["a" * 40, "b" * 40, "c" * 40])
    chunks = split_thread(text, limit=60)
    _check(chunks, 60)
    assert [c.split(" (")[0] for c in chunks] == ["a" * 40, "b" * 40, "c" * 40]


def test_splits_on_sentences_then_words_and_loses_nothing() -> None:
    text = "One fine sentence here. Another fine sentence there! " * 10
    chunks = split_thread(text, limit=70)
    _check(chunks, 70)
    body = " ".join(c.rsplit(" (", 1)[0] for c in chunks)
    assert body.split() == text.split()
    assert all(c.split(" (")[0].endswith((".", "!")) for c in chunks)


def test_long_sentence_splits_on_words() -> None:
    text = " ".join(f"word{i}" for i in range(80))
    chunks = split_thread(text, limit=50)
    _check(chunks, 50)
    assert " ".join(c.rsplit(" (", 1)[0] for c in chunks).split() == text.split()


def test_oversize_word_is_cut_by_characters() -> None:
    chunks = split_thread("x" * 200, limit=60)
    _check(chunks, 60)
    assert "".join(c.rsplit(" (", 1)[0] for c in chunks) == "x" * 200


def test_custom_length_function_counts_inside_limit() -> None:
    def weighted(s: str) -> int:
        return len(s) + s.count("e")

    text = "eee eee eee eee eee eee eee eee eee eee"
    chunks = split_thread(text, limit=30, length=weighted)
    assert len(chunks) > 1
    _check(chunks, 30, weighted)


def test_counter_width_grows_with_ten_plus_posts() -> None:
    chunks = split_thread(" ".join(["lorem ipsum dolor"] * 80), limit=40)
    assert len(chunks) >= 10
    _check(chunks, 40)


def test_limit_too_small() -> None:
    with pytest.raises(ValidationError):
        split_thread("word " * 50, limit=5)
    with pytest.raises(ValidationError):
        split_thread("word " * 50, limit=12, length=lambda s: 20 * len(s))


def test_unsplittable_character() -> None:
    with pytest.raises(ValidationError):
        split_thread("ab" * 100, limit=20, length=lambda s: 30 * len(s) if len(s) == 1 else len(s))


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_private_use_input_is_not_corrupted(platform: str) -> None:
    src = "\ue000 #tag \ue001 https://x.co/a **b** `c` \uf8ff"
    assert fmt(src, platform) == "\ue000 #tag \ue001 https://x.co/a \U0001d41b \U0001d68c \uf8ff"


def test_protected_fragment_inside_code_is_restored() -> None:
    assert fmt("`a #tag`") == "\U0001d68a #tag"


def test_many_protected_fragments_exceed_private_use_block() -> None:
    src = " ".join(f"#t{i}" for i in range(7000))
    assert fmt(src) == src
