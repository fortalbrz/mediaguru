"""LLM drafting of posts: one instruction in, one post per platform and language out.

``pyllmrouter`` (extra ``llm``) is imported lazily, so the core package never needs it. A
:class:`DraftSession` wraps one chat (so follow-ups such as "make the X post shorter" keep their context), asks the
model for every post in one reply delimited by markers (``===LINKEDIN:pt-BR===``), checks each post against its
platform limit and asks the model once to shorten the ones that are too long. Text is never truncated here:
posts that still do not fit are returned flagged (``Draft.problems``) and :func:`ensure_valid` turns that into an
error for callers that cannot show them.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from mediaguru.config import LINKEDIN_LIMIT, Settings
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.models import Post

logger = logging.getLogger(__name__)

_MARKER = re.compile(r"^===(LINKEDIN|X)(?::([A-Za-z]{2,3}(?:-[A-Za-z]{2})?))?===[ \t]*$", re.MULTILINE)

DEFAULT_LINKEDIN_PROMPT = (
    "LinkedIn: a professional, insightful post for a business audience: a strong first line (hook), short "
    "paragraphs, concrete takeaways, a closing question or call to action and a few relevant hashtags. "
    "Use plenty of emoji as visual bullets and accents."
)
DEFAULT_X_PROMPT = (
    "X: an informal, punchy, conversational post: direct, a bit playful, one clear idea, optional hashtags. "
    "Use plenty of emoji."
)


class ChatLike(Protocol):
    """The part of a ``pyllmrouter`` chat that drafting uses."""

    def set_system_message(self, text: str, /) -> None:
        """Set the system prompt."""

    async def achat(self, prompt: str, /) -> str:
        """Send a user turn and return the reply (history is kept by the chat)."""


@dataclass(frozen=True, slots=True)
class Draft:
    """One drafted post.

    Attributes:
        platform: ``"x"`` or ``"linkedin"``.
        language: BCP-47 tag, or None when no languages are configured.
        text: The post text exactly as the model wrote it.
        length: Length as the platform counts it (X: weighted, emoji = 2).
        limit: The platform limit for this account.
        problems: Why it cannot be published as is (empty: ok).
    """

    platform: str
    language: str | None
    text: str
    length: int
    limit: int
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the post passes the platform validation."""
        return not self.problems

    def to_dict(self) -> dict[str, object]:
        """JSON friendly view (CLI ``--json``, REST, MCP)."""
        return {
            "platform": self.platform,
            "language": self.language,
            "text": self.text,
            "length": self.length,
            "limit": self.limit,
            "ok": self.ok,
            "problems": list(self.problems),
        }


def default_chat(settings: Settings) -> ChatLike:
    """Create a ``pyllmrouter`` chat for ``settings.llm_provider`` / ``settings.llm_model``.

    Args:
        settings: Loaded settings (provider and model may be None: auto-detect).

    Returns:
        A chat with no history.

    Raises:
        ConfigError: ``pyllmrouter`` is not installed or no provider is usable.
    """
    try:
        from pyllmrouter import LLMError, create_chat
    except ImportError as exc:
        raise ConfigError('drafting needs pyllmrouter: pip install "mediaguru[llm]"') from exc
    try:
        return create_chat(settings.llm_provider, settings.llm_model)
    except LLMError as exc:
        raise ConfigError(f"LLM provider unavailable: {exc}") from exc


class _NeverRaised(Exception):  # ruff: ignore[error-suffix-on-exception-name]
    """Stands in for ``pyllmrouter.LLMError`` when that package is not installed (nothing to catch)."""


async def _say(chat: ChatLike, prompt: str) -> str:
    """One chat turn; any ``pyllmrouter`` failure (provider unusable, timeout...) becomes ``ConfigError``."""
    try:
        from pyllmrouter import LLMError
    except ImportError:
        LLMError = _NeverRaised  # ruff: ignore[non-lowercase-variable-in-function]
    try:
        return await chat.achat(prompt)
    except LLMError as exc:
        raise ConfigError(f"LLM request failed: {exc}") from exc


def _limits(settings: Settings) -> dict[str, int]:
    """Platform limits for this configuration."""
    return {"linkedin": LINKEDIN_LIMIT, "x": settings.x_limit}


def _marker(platform: str, language: str | None) -> str:
    """The delimiter line the model must emit before a post."""
    return f"==={platform.upper()}{f':{language}' if language else ''}==="


def _platforms(settings: Settings) -> tuple[str, ...]:
    """Configured platforms in the fixed order LinkedIn, X (stable output whatever the config order)."""
    return tuple(p for p in ("linkedin", "x") if p in settings.platforms)


def _slots(settings: Settings) -> list[tuple[str, str | None]]:
    """Every (platform, language) post of this configuration, language-major."""
    return [(p, lang) for lang in settings.languages or (None,) for p in _platforms(settings)]


def build_system(settings: Settings) -> str:
    """The system prompt: roles, style prompts, limits, localization rules and the reply format.

    Args:
        settings: Settings (custom prompts, tier, languages, platforms).

    Returns:
        The prompt. The limits are always appended by code, whatever the custom prompts say.
    """
    limits = _limits(settings)
    styles = {
        "linkedin": settings.linkedin_prompt or DEFAULT_LINKEDIN_PROMPT,
        "x": settings.x_prompt or DEFAULT_X_PROMPT,
    }
    parts = ["You write social media posts from the user's instructions. Plain text only (no Markdown)."]
    parts += [styles[p] for p in _platforms(settings)]
    parts.append(
        "HARD LIMITS, never exceeded: "
        + "; ".join(f"{'LinkedIn' if p == 'linkedin' else 'X'} {limits[p]} characters" for p in _platforms(settings))
        + ". On X an emoji counts as 2 characters and any URL as 23. Count before answering."
    )
    if settings.languages:
        primary, *others = settings.languages
        parts.append(
            f"Languages: write the original post in {primary}. "
            + (
                f"Then localize it (do not translate word for word) for: {', '.join(others)}. Write each version as "
                "a native of that country would write it from scratch: natural, colloquial, with local idioms, "
                "examples, and number/date/currency formats; keep the facts, the message and the emoji style. "
                if others
                else ""
            )
            + "Each language gets its own post on every platform, within that platform's limit."
        )
    layout = "\n".join(f"{_marker(p, lang)}\n<post text>" for p, lang in _slots(settings))
    parts.append(f"Reply with exactly these blocks and nothing else:\n{layout}")
    return "\n\n".join(parts)


def parse_reply(reply: str, platforms: Sequence[str], languages: Sequence[str]) -> list[tuple[str, str | None, str]]:
    """Split a model reply into ``(platform, language, text)`` in the order platforms/languages were asked for.

    Args:
        reply: Raw model text. Anything before the first marker is ignored.
        platforms: Expected platforms.
        languages: Expected languages (empty: markers carry no language).

    Returns:
        The posts, language-major.

    Raises:
        ValidationError: A marker is missing, repeated or has an empty post.
    """
    found: dict[tuple[str, str | None], str] = {}
    matches = list(_MARKER.finditer(reply))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(reply)
        language = m.group(2)
        if language:  # tolerate "pt-br" from the model
            head, _, tail = language.partition("-")
            language = f"{head.lower()}-{tail.upper()}" if tail else head.lower()
        key = (m.group(1).lower(), language)
        if key in found:
            raise ValidationError(f"model reply has {m.group(0)} twice")
        found[key] = reply[m.end() : end].strip()
    out: list[tuple[str, str | None, str]] = []
    for lang in languages or (None,):
        for platform in platforms:
            text = found.get((platform, lang))
            label = f"{platform.upper()}{f' ({lang})' if lang else ''}"
            if text is None:
                raise ValidationError(f"model reply is missing the {label} post")
            if not text:
                raise ValidationError(f"model reply has an empty {label} post")
            out.append((platform, lang, text))
    return out


def ensure_valid(drafts: list[Draft]) -> list[Draft]:
    """Return ``drafts`` unchanged, or raise when any of them cannot be published.

    Args:
        drafts: Result of :meth:`DraftSession.adraft`.

    Returns:
        The same list.

    Raises:
        ValidationError: Lists every problem with its platform and language.
    """
    problems = [f"{d.platform}{f'/{d.language}' if d.language else ''}: {p}" for d in drafts for p in d.problems]
    if problems:
        raise ValidationError("; ".join(problems))
    return drafts


class DraftSession:
    """A drafting conversation: one LLM chat, any number of turns."""

    def __init__(self, settings: Settings, chat_factory: Callable[[Settings], ChatLike] | None = None) -> None:
        """Bind the session to its settings; the chat is created on the first turn.

        Args:
            settings: Loaded settings.
            chat_factory: Builds the chat (default :func:`default_chat`; tests inject a fake).
        """
        self.settings = settings
        self._factory = chat_factory
        self._chat: ChatLike | None = None

    def _ask(self) -> ChatLike:
        """The chat, created (with its system prompt) on first use."""
        if self._chat is None:
            self._chat = (self._factory or default_chat)(self.settings)
            self._chat.set_system_message(build_system(self.settings))
        return self._chat

    def _reminder(self) -> str:
        """Per-turn format reminder (models drift in long chats)."""
        blocks = ", ".join(_marker(p, lang) for p, lang in _slots(self.settings))
        return f"Reply with exactly these blocks: {blocks}."

    def _draft(self, parsed: list[tuple[str, str | None, str]]) -> list[Draft]:
        """Measure and validate parsed posts."""
        from mediaguru.platforms import build
        from mediaguru.platforms.x import x_weighted_length

        limits = _limits(self.settings)
        drafts = []
        for platform, language, text in parsed:
            length = x_weighted_length(text) if platform == "x" else len(text)
            problems = tuple(build(platform, self.settings).validate(Post(text=text)))
            drafts.append(Draft(platform, language, text, length, limits[platform], problems))
        return drafts

    async def adraft(self, instruction: str) -> list[Draft]:
        """Create (or revise, on later turns) the posts for ``instruction``.

        Args:
            instruction: What to write about, or how to change the previous drafts.

        Returns:
            One draft per platform and language; over-limit ones are shortened once, then flagged, never cut.

        Raises:
            ValidationError: Empty instruction or a model reply that does not follow the format.
            ConfigError: The LLM could not be set up.
        """  # ruff: ignore[docstring-extraneous-exception]
        if not instruction.strip():
            raise ValidationError("instruction must not be empty")
        chat = self._ask()
        languages, platforms = self.settings.languages, _platforms(self.settings)
        reply = await _say(chat, f"{instruction.strip()}\n\n{self._reminder()}")
        drafts = self._draft(parse_reply(reply, platforms, languages))
        too_long = [d for d in drafts if not d.ok]
        if too_long:
            logger.info("%d draft(s) over the limit; asking the model to shorten", len(too_long))
            listing = "; ".join(
                f"{d.platform}{f'/{d.language}' if d.language else ''}: {d.length} > {d.limit}" for d in too_long
            )
            retry = (
                f"These posts are over their limit ({listing}). Rewrite them shorter, keeping the message and the "
                f"emoji style, and send ALL posts again. {self._reminder()}"
            )
            try:
                drafts = self._draft(parse_reply(await _say(chat, retry), platforms, languages))
            except (ValidationError, ConfigError):
                logger.warning("shortened reply was unusable; keeping the first drafts (flagged)")
        return drafts


def draft(
    settings: Settings, instruction: str, chat_factory: Callable[[Settings], ChatLike] | None = None
) -> list[Draft]:
    """One-shot synchronous drafting.

    Args:
        settings: Loaded settings.
        instruction: What to write about.
        chat_factory: Builds the chat (default :func:`default_chat`).

    Returns:
        See :meth:`DraftSession.adraft`.
    """
    return asyncio.run(DraftSession(settings, chat_factory).adraft(instruction))
