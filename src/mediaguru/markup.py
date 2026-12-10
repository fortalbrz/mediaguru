"""Markdown-ish text to platform text, and thread splitting.

Neither X nor LinkedIn renders Markdown, so ``**bold**``, ``*italic*`` / ``_italic_`` and `` `code` `` are mapped
to the Unicode Mathematical Alphanumeric Symbols (bold, italic, bold-italic, monospace). Characters without a
styled twin (accents, emoji, CJK, punctuation) pass through; ``#hashtags``, ``@mentions`` and URLs are never
restyled. LinkedIn's reserved-character escaping is the platform's job (``escape_commentary``), not done here.
"""  # noqa: E501

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from mediaguru.config import PLATFORMS
from mediaguru.errors import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# (upper A, lower a, digit 0) code points of each styled block; None = no styled digits.
_BLOCKS: dict[str, tuple[int, int, int | None]] = {
    "bold": (0x1D400, 0x1D41A, 0x1D7CE),
    "italic": (0x1D434, 0x1D44E, None),
    "bold_italic": (0x1D468, 0x1D482, None),
    "mono": (0x1D670, 0x1D68A, 0x1D7F6),
}
_HOLES = {"italic": {"h": "\u210e"}}  # U+1D455 is unassigned; Planck constant stands in


def _table(style: str) -> dict[int, str]:
    """Translation table ASCII -> styled letters for ``style``."""
    upper, lower, digit = _BLOCKS[style]
    table = {ord("A") + i: chr(upper + i) for i in range(26)}
    table.update({ord("a") + i: chr(lower + i) for i in range(26)})
    if digit is not None:
        table.update({ord("0") + i: chr(digit + i) for i in range(10)})
    table.update({ord(k): v for k, v in _HOLES.get(style, {}).items()})
    return table


_TABLES = {name: _table(name) for name in _BLOCKS}
_PROTECTED = re.compile(r"https?://[^\s<>()]+|(?<![\w/])[#@]\w+")
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD_ITALIC = re.compile(r"(?<![*\w])\*\*\*(?!\s)(.+?)(?<!\s)\*\*\*(?![*\w])")
_BOLD = re.compile(r"(?<![*\w])\*\*(?!\s)(.+?)(?<!\s)\*\*(?![*\w])|(?<![_\w])__(?!\s)(.+?)(?<!\s)__(?![_\w])")
_ITALIC = re.compile(r"(?<![*\w])\*(?![\s*])(.+?)(?<![\s*])\*(?![*\w])|(?<![_\w])_(?![\s_])(.+?)(?<![\s_])_(?![_\w])")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_BULLET = re.compile(r"^([ \t]*)[-*+][ \t]+(?=\S)", re.MULTILINE)
# Private-use ranges (BMP, plane 15, plane 16) whose characters stand in for protected fragments while spans are
# styled. Characters already present in the input are skipped, so the input is never corrupted.
_PUA_RANGES = (range(0xE000, 0xF900), range(0xF0000, 0xFFFFE), range(0x100000, 0x10FFFE))


def _placeholders(text: str) -> Iterator[str]:
    """Yield private-use characters that do not occur in ``text``."""
    used = set(text)
    for block in _PUA_RANGES:
        for cp in block:
            if chr(cp) not in used:
                yield chr(cp)


def style_text(text: str, style: str) -> str:
    """Convert ASCII letters/digits of ``text`` to a Unicode styled alphabet.

    Args:
        text: Source text.
        style: ``"bold"``, ``"italic"``, ``"bold_italic"`` or ``"mono"``.

    Returns:
        The styled text; every other character is unchanged.

    Raises:
        ValidationError: Unknown ``style``.
    """  # noqa: E501
    if style not in _TABLES:
        raise ValidationError(f"unknown style {style!r}; expected one of {sorted(_TABLES)}")  # noqa: TRY003
    return text.translate(_TABLES[style])


def format_text(text: str, *, platform: str) -> str:
    """Convert Markdown-ish ``text`` to plain text with Unicode styling for ``platform``.

    Supported: ``**bold**``, ``*italic*`` / ``_italic_``, ``***bold italic***``, `` `code` ``, ``# headings``
    (bold), ``- bullets`` (``•``) and ``[label](url)`` (``label (url)``). ``#hashtags``, ``@mentions`` and URLs
    are kept untouched.

    Args:
        text: Markdown-ish source.
        platform: ``"x"`` or ``"linkedin"``.

    Returns:
        Text ready for ``Post.text``.

    Raises:
        ValidationError: Unknown ``platform``.
    """  # noqa: E501
    if platform not in PLATFORMS:
        raise ValidationError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")  # noqa: TRY003
    free = _placeholders(text)
    stash: dict[int, str] = {}

    def keep(value: str) -> str:
        mark = next(free)
        stash[ord(mark)] = value
        return mark

    text = _LINK.sub(lambda m: f"{m[1]} ({m[2]})", text)
    text = _HEADING.sub(lambda m: f"**{m[1]}**", text)
    text = _BULLET.sub(lambda m: f"{m[1]}• ", text)
    text = _PROTECTED.sub(lambda m: keep(m[0]), text)
    text = _CODE.sub(lambda m: keep(style_text(m[1], "mono")), text)
    for pattern, style in ((_BOLD_ITALIC, "bold_italic"), (_BOLD, "bold"), (_ITALIC, "italic")):
        text = pattern.sub(_styler(style), text)
    while True:  # a code span can itself hold a placeholder; restore until none is left
        restored = text.translate(stash)
        if restored == text:
            return text
        text = restored


def _styler(style: str) -> Callable[[re.Match[str]], str]:
    """Replacement function styling whichever capture group of the span pattern matched."""
    return lambda m: style_text(next(g for g in m.groups() if g is not None), style)


def split_thread(text: str, *, limit: int = 280, length: Callable[[str], int] = len) -> list[str]:
    """Split ``text`` into posts of at most ``limit`` (as measured by ``length``) for a thread.

    Cuts at paragraph, then sentence, then word boundaries (a character cut only for a single oversize word).
    When more than one post results, a `` (i/n)`` counter is appended to each and counted inside the limit.

    Args:
        text: Source text.
        limit: Maximum length of each post.
        length: Length function (``x_weighted_length`` for X).

    Returns:
        The posts in order; ``[]`` for blank text.

    Raises:
        ValidationError: ``limit`` is too small to hold any content.
    """  # noqa: E501
    text = text.strip()
    if not text:
        return []
    if length(text) <= limit:
        return [text]
    for n in range(2, len(text) + 2):
        budget = limit - max(length(f" ({i}/{n})") for i in range(1, n + 1))
        if budget < 1:
            raise ValidationError(f"limit {limit} is too small for a numbered thread")  # noqa: TRY003
        chunks = _paragraphs(text, budget, length)
        if len(chunks) <= n:
            total = len(chunks)
            return [f"{c} ({i}/{total})" for i, c in enumerate(chunks, 1)]
    raise ValidationError("cannot split text into a thread")  # noqa: TRY003


def _pack(
    units: list[str],
    sep: str,
    budget: int,
    length: Callable[[str], int],
    deeper: Callable[..., list[str]],
) -> list[str]:
    """Greedily join ``units`` with ``sep``; units that alone exceed ``budget`` go to ``deeper``."""
    chunks: list[str] = []
    cur = ""
    for unit in units:
        if length(unit) > budget:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.extend(deeper(unit, budget, length))
            continue
        cand = f"{cur}{sep}{unit}" if cur else unit
        if length(cand) <= budget:
            cur = cand
        else:
            chunks.append(cur)
            cur = unit
    if cur:
        chunks.append(cur)
    return chunks


def _paragraphs(text: str, budget: int, length: Callable[[str], int]) -> list[str]:
    """Pack paragraphs (blank-line separated)."""
    return _pack([p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()], "\n\n", budget, length, _sentences)


def _sentences(text: str, budget: int, length: Callable[[str], int]) -> list[str]:
    """Pack sentences of one oversize paragraph."""
    return _pack(re.split(r"(?<=[.!?…])\s+", " ".join(text.split())), " ", budget, length, _words)


def _words(text: str, budget: int, length: Callable[[str], int]) -> list[str]:
    """Pack words of one oversize sentence."""
    return _pack(text.split(), " ", budget, length, _characters)


def _characters(text: str, budget: int, length: Callable[[str], int]) -> list[str]:
    """Last resort: cut one oversize word by characters."""
    chunks: list[str] = []
    cur = ""
    for ch in text:
        if length(ch) > budget:
            raise ValidationError(f"limit too small to hold the character {ch!r}")  # noqa: TRY003
        if length(cur + ch) > budget:
            chunks.append(cur)
            cur = ""
        cur += ch
    if cur:
        chunks.append(cur)
    return chunks
