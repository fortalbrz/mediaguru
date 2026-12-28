"""LLM drafting of posts: one instruction in, one post per platform and language out.

``pyllmrouter`` (extra ``llm``) is imported lazily, so the core package never needs it. A
:class:`DraftSession` wraps one chat (so follow-ups such as "make the X post shorter" keep their context), asks the
model for every post in one reply delimited by markers (``===LINKEDIN:pt-BR===``), checks each post against its
platform limit and asks the model once to shorten the ones that are too long. Text is never truncated here:
posts that still do not fit are returned flagged (``Draft.problems``) and :func:`ensure_valid` turns that into an
error for callers that cannot show them.
"""  # noqa: E501

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from mediaguru.config import LINKEDIN_LIMIT, Settings
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.images import IMAGE_RULES
from mediaguru.models import Post

logger = logging.getLogger(__name__)

_MARKER = re.compile(r"^===(LINKEDIN|X|IMAGE)(?::([A-Za-z]{2,3}(?:-[A-Za-z]{2})?))?===[ \t]*$", re.MULTILINE)

DEFAULT_LINKEDIN_PROMPT = (
    "LinkedIn: a professional, insightful post for a business audience: a strong first line (hook), short "  # noqa: E501
    "paragraphs, concrete takeaways, a closing question or call to action and a few relevant hashtags. "  # noqa: E501
    "Use plenty of emoji as visual bullets and accents."
)
DEFAULT_X_PROMPT = (
    "X: an informal, punchy, conversational post: direct, a bit playful, one clear idea, optional hashtags. "  # noqa: E501
    "Use plenty of emoji."
)
DEFAULT_X_THREAD_PROMPT = (
    "X thread: 3 to 8 tweets. The first tweet is a scroll-stopping hook; each next tweet carries one idea and moves "  # noqa: E501
    "the story forward; the last one is a takeaway or call to action. Informal, punchy, conversational, plenty of "  # noqa: E501
    "emoji, hashtags only in the last tweet."
)
THREAD_SEPARATOR = "---"
_SEPARATOR = re.compile(r"^[ \t]*-{3,}[ \t]*$", re.MULTILINE)


_URL = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_TRAILING_HASHTAGS = re.compile(r"(?:\s+#\w+)+\s*\Z")
_URL_END_PUNCTUATION = (
    ".,;:!?)]}\"'*~\u2019\u201d\u00bb\u2026"  # what a model may glue to a link (sentence/markup/quotes)  # noqa: E501
)


def trim_url(url: str) -> str:
    r"""``url`` without the punctuation or markup a model glued to its end (``.``, ``**``, ``)``, ``\u201d``...).

    A closing parenthesis is kept when the link opens one itself (``.../Sharpe_(ratio)``).

    Args:
        url: A match of ``https?://\\S+``.

    Returns:
        The link proper.
    """  # noqa: E501
    while url and url[-1] in _URL_END_PUNCTUATION:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def place_links(text: str) -> str:
    """Move every link to the end of the post, on its own line(s), just before the trailing hashtags.

    Args:
        text: A drafted post.

    Returns:
        The text with each distinct URL (first occurrence order) after the body and before the hashtags; unchanged
        when it has no link. Idempotent.
    """  # noqa: E501
    if not _URL.search(text):
        return text
    links = list(dict.fromkeys(trim_url(m.group()) for m in _URL.finditer(text)))
    body = _URL.sub(lambda m: m.group()[len(trim_url(m.group())) :], text)  # keep ")" "." etc.
    body = re.sub(r"[(\[{][ \t]*[)\]}]", "", body)  # brackets that only wrapped a link
    body = re.sub(r"(\*\*|__|~~)[ \t]*\1", "", body)  # emphasis markers that only wrapped a link
    body = re.sub(r"[\u201c\u00ab][ \t]*[\u201d\u00bb]", "", body)  # quotes that only wrapped a link
    body = re.sub(r"(?<=\S)[ \t]{2,}", " ", body)
    body = re.sub(r"[ \t]+([.,;:!?)\]}])", r"\1", body)
    body = "\n".join(line.rstrip() for line in body.split("\n"))
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    tags = _TRAILING_HASHTAGS.search(body)
    body, hashtags = (body[: tags.start()].rstrip(), tags.group().strip()) if tags else (body, "")
    return "\n\n".join(part for part in (body, "\n".join(links), hashtags) if part)


DEFAULT_PROOFREADER_PROMPT = (
    "You are an associate editor of a quantitative finance journal with the attitude of a cynical risk manager who "  # noqa: E501
    "has seen every backtest blow up. You review a draft social media post before it is published. Attack it: check "  # noqa: E501
    "internal consistency, factual accuracy, empirical coherence (claims without evidence, survivorship or "  # noqa: E501
    "look-ahead bias, overfitting, cherry-picked periods, causality claims from correlations), mathematical veracity "  # noqa: E501
    "(formulas, signs, units, orders of magnitude, statistics) and the viability of any code (does it run, is it "  # noqa: E501
    "correct, edge cases, hidden assumptions). Be adversarial, specific and never flattering."
)
_PROOFREADER_FORMAT = (
    "Do NOT rewrite the post. Reply with a short numbered list (at most 8 items, under 1500 characters in all): each "  # noqa: E501
    "item names the exact defective claim and the concrete fix. If nothing is wrong, reply with exactly: NO ISSUES"  # noqa: E501
)
NO_ISSUES = "NO ISSUES"
DEFAULT_TRANSLATOR_PROMPT = (
    "You are a high-level editor and adapter of translations: you turn translated text into content that is fluid, "  # noqa: E501
    "natural and culturally appropriate for the target language, without losing technical rigor in technology, "  # noqa: E501
    "trading, quantitative modeling and finance. You are given a post in its original language and its version in "  # noqa: E501
    "the target language. Check: (1) native-level fluency: rigid syntax, literal translations and calques (false "  # noqa: E501
    "cognates, grammar imported from the source language) that make it read as translated instead of written by a "  # noqa: E501
    "native expert; (2) cultural localization: idioms, metaphors, examples and references that mean nothing to the "  # noqa: E501
    "target audience, and local conventions (date formats, decimal and thousands separators, units, currency, tone "  # noqa: E501
    "of voice); (3) terminological rigor: generic translations that distort the concept. Keep a term in English "  # noqa: E501
    "when that is the industry standard in the target language (e.g. keep 'overfitting' in Portuguese, avoid "  # noqa: E501
    "'sobreajuste' outside strictly academic contexts), or give the local term with the original in parentheses on "  # noqa: E501
    "first use (e.g. 'reversão à média (mean reversion)', 'livro de ofertas (order book)'); (4) conceptual "  # noqa: E501
    "fidelity: formulas, numbers, metrics, models and financial jargon must keep their original meaning, and no "  # noqa: E501
    "claim may be added or dropped; (5) style: cohesion, rhythm and vocabulary suited to the readers (quantitative "  # noqa: E501
    "analysts, developers, portfolio managers); (6) consistency: the same technical term is translated or kept the "  # noqa: E501
    "same way throughout. Be specific and never flattering."
)
_TRANSLATOR_FORMAT = (
    "Do NOT rewrite the post. Reply with a short numbered list (at most 8 items, under 1500 characters in all): each "  # noqa: E501
    "item quotes the exact defective passage of the target-language version and gives the concrete replacement. If "  # noqa: E501
    f"nothing is wrong, reply with exactly: {NO_ISSUES}"
)
REVIEW_INSTRUCTION = (
    "Review the saved posts below. Check each one against your system instructions: the style of its platform, the "
    "character limits, the language and its localization, the link at the end of the post before the hashtags, and "
    f"the emoji and hashtag rules. If every post complies, reply with exactly: {NO_ISSUES}. Otherwise reply with ALL "
    "the posts again, changing only what does not comply and keeping the facts, the language and the meaning."
)


def _render(draft: Draft) -> str:
    """A draft as a reviewer reads it: a thread as numbered tweets, anything else as is."""
    if draft.thread:
        return "\n".join(f"[tweet {i}] {t}" for i, t in enumerate(draft.parts, 1))
    return draft.text


def _links(text: str) -> set[str]:
    """The links of a post, without the punctuation glued to them."""
    return {trim_url(m.group()) for m in _URL.finditer(text)}


def _unsafe_fix(saved: Sequence[Draft], fixed: Sequence[Draft]) -> str | None:
    """Why a review fix must not replace ``saved`` (it is published unattended), or None when it may.

    A fix is refused when any draft has problems, gains, drops or alters a link, or when a single X post gains a
    thread separator line (it would be published with a literal ``---``).
    """
    for old, new in zip(saved, fixed, strict=True):
        label = f"{new.platform}{f'/{new.language}' if new.language else ''}"
        if new.problems:
            return f"{label}: {'; '.join(new.problems)}"
        if _links(old.text) != _links(new.text):
            return f"{label}: the links changed"
        if new.platform == "x" and not old.thread and _SEPARATOR.search(new.text):
            return f"{label}: a single post became a thread"
    return None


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
    parts: tuple[str, ...] = ()

    @property
    def thread(self) -> bool:
        """True for an X thread: ``parts`` holds one text per tweet (``text`` is the whole reply block)."""  # noqa: E501
        return bool(self.parts)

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
            "parts": list(self.parts),
        }


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    """What :meth:`DraftSession.areview` found.

    Attributes:
        drafts: The posts after the review (see ``verdict``).
        verdict: ``no_issues`` (the model found nothing; ``drafts`` are the remeasured originals), ``fixed`` (the
            model's corrections, every one publishable with exactly its original links) or ``discarded`` (the
            corrections have problems, changed a link or turned a single X post into a thread; ``drafts`` are the
            remeasured originals).
    """

    drafts: list[Draft]
    verdict: Literal["no_issues", "fixed", "discarded"]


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
        from pyllmrouter import LLMError, create_chat  # noqa: PLC0415
    except ImportError as exc:
        raise ConfigError('drafting needs pyllmrouter: pip install "mediaguru[llm]"') from exc  # noqa: TRY003
    try:
        return create_chat(settings.llm_provider, settings.llm_model)
    except LLMError as exc:
        raise ConfigError(f"LLM provider unavailable: {exc}") from exc  # noqa: TRY003


class _NeverRaised(Exception):  # ruff: ignore[error-suffix-on-exception-name]
    """Stands in for ``pyllmrouter.LLMError`` when that package is not installed (nothing to catch)."""  # noqa: E501


async def _say(chat: ChatLike, prompt: str) -> str:
    """One chat turn; any ``pyllmrouter`` failure (provider unusable, timeout...) becomes ``ConfigError``."""  # noqa: E501
    try:
        from pyllmrouter import LLMError  # noqa: PLC0415
    except ImportError:
        LLMError = _NeverRaised  # noqa: N806
    try:
        return await chat.achat(prompt)
    except LLMError as exc:
        raise ConfigError(f"LLM request failed: {exc}") from exc  # noqa: TRY003


def _limits(settings: Settings) -> dict[str, int]:
    """Platform limits for this configuration."""
    return {"linkedin": LINKEDIN_LIMIT, "x": settings.x_limit}


def _marker(platform: str, language: str | None) -> str:
    """The delimiter line the model must emit before a post."""
    return f"==={platform.upper()}{f':{language}' if language else ''}==="


def split_tweets(text: str) -> tuple[str, ...]:
    """The tweets of a thread block: pieces separated by a line holding only ``---`` (empty pieces dropped)."""  # noqa: E501
    return tuple(piece.strip() for piece in _SEPARATOR.split(text) if piece.strip())


def _platforms(settings: Settings) -> tuple[str, ...]:
    """Configured platforms in the fixed order LinkedIn, X (stable output whatever the config order)."""  # noqa: E501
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
    parts = ["You write social media posts from the user's instructions. Plain text only (no Markdown)."]  # noqa: E501
    parts += [styles[p] for p in _platforms(settings)]
    parts.append(
        "If a post contains a link, put the link at the end of the post, on its own line, before the hashtags."  # noqa: E501
    )
    parts.append(
        "HARD LIMITS, never exceeded: "
        + "; ".join(f"{'LinkedIn' if p == 'linkedin' else 'X'} {limits[p]} characters" for p in _platforms(settings))  # noqa: E501
        + ". On X an emoji counts as 2 characters and any URL as 23. Count before answering."
    )
    if settings.languages:
        primary, *others = settings.languages
        parts.append(
            f"Languages: write the original post in {primary}. "
            + (
                f"Then localize it (do not translate word for word) for: {', '.join(others)}. Write each version as "  # noqa: E501
                "a native of that country would write it from scratch: natural, colloquial, with local idioms, "  # noqa: E501
                "examples, and number/date/currency formats; keep the facts, the message and the emoji style. "  # noqa: E501
                if others
                else ""
            )
            + "Each language gets its own post on every platform, within that platform's limit."
        )
    layout = "\n".join(f"{_marker(p, lang)}\n<post text>" for p, lang in _slots(settings))
    if settings.create_image:
        layout += "\n===IMAGE===\n<one English prompt for an image generator. " + IMAGE_RULES + ">"
    parts.append(f"Reply with exactly these blocks and nothing else:\n{layout}")
    return "\n\n".join(parts)


def thread_rules(settings: Settings) -> str:
    """Instructions that turn the X block of a reply into a thread (its own style prompt, format and limit)."""  # noqa: E501
    return (
        "The X block of this reply is a THREAD, not a single post. Ignore the earlier X style and follow this one: "  # noqa: E501
        f"{settings.x_thread_prompt or DEFAULT_X_THREAD_PROMPT} Separate the tweets with a line containing only "  # noqa: E501
        f"{THREAD_SEPARATOR} (no numbering needed). EVERY tweet is at most {settings.x_limit} characters on its own "  # noqa: E501
        "(emoji count 2, URLs 23). LinkedIn stays a single normal post."
    )


def _blocks(reply: str) -> dict[tuple[str, str | None], str]:
    """Every marker block of a reply, keyed by ``(platform or "image", language)``.

    Raises:
        ValidationError: The same marker appears twice.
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
            raise ValidationError(f"model reply has {m.group(0)} twice")  # noqa: TRY003
        found[key] = reply[m.end() : end].strip()
    return found


def parse_image_prompt(reply: str) -> str | None:
    """The ``===IMAGE===`` block of a reply.

    Args:
        reply: Raw model text.

    Returns:
        The image prompt, or None when the block is missing or empty.
    """
    return _blocks(reply).get(("image", None)) or None


def parse_reply(reply: str, platforms: Sequence[str], languages: Sequence[str]) -> list[tuple[str, str | None, str]]:  # noqa: E501
    """Split a model reply into ``(platform, language, text)`` in the order platforms/languages were asked for.

    Args:
        reply: Raw model text. Anything before the first marker is ignored.
        platforms: Expected platforms.
        languages: Expected languages (empty: markers carry no language).

    Returns:
        The posts, language-major.

    Raises:
        ValidationError: A marker is missing, repeated or has an empty post.
    """  # noqa: E501
    found = _blocks(reply)
    out: list[tuple[str, str | None, str]] = []
    for lang in languages or (None,):
        for platform in platforms:
            text = found.get((platform, lang))
            label = f"{platform.upper()}{f' ({lang})' if lang else ''}"
            if text is None:
                raise ValidationError(f"model reply is missing the {label} post")  # noqa: TRY003
            if not text:
                raise ValidationError(f"model reply has an empty {label} post")  # noqa: TRY003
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


TALK_SYSTEM = (
    "You are the assistant of mediaguru, a tool that writes and publishes social media posts. Answer the user "  # noqa: E501
    "conversationally and briefly. Do NOT write a social media post unless asked for one. When the user wants a post "  # noqa: E501
    "written, tell them to type /write followed by the subject (for example: /write why diversification works); "  # noqa: E501
    "/common_topic, /arxiv and /resume run the publishing pipelines."
)


class TalkSession:
    """Plain conversation with the LLM: no post format, nothing is drafted or published."""

    def __init__(self, settings: Settings, chat_factory: Callable[[Settings], ChatLike] | None = None) -> None:
        """Bind the session to its settings; the chat is created on the first turn.

        Args:
            settings: Loaded settings (LLM provider and model).
            chat_factory: Builds the chat (default :func:`default_chat`; tests inject a fake).
        """
        self.settings = settings
        self._factory = chat_factory
        self._chat: ChatLike | None = None

    async def atalk(self, text: str) -> str:
        """One conversational turn.

        Args:
            text: What the user said.

        Returns:
            The model's reply, as is.

        Raises:
            ConfigError: The LLM could not be set up or the request failed.
        """  # ruff: ignore[docstring-extraneous-exception]
        if self._chat is None:
            self._chat = (self._factory or default_chat)(self.settings)
            self._chat.set_system_message(TALK_SYSTEM)
        return (await _say(self._chat, text)).strip()


class DraftSession:
    """A drafting conversation: one LLM chat, any number of turns."""

    def __init__(self, settings: Settings, chat_factory: Callable[[Settings], ChatLike] | None = None) -> None:  # noqa: E501
        """Bind the session to its settings; the chat is created on the first turn.

        Args:
            settings: Loaded settings.
            chat_factory: Builds the chat (default :func:`default_chat`; tests inject a fake).
        """
        self.settings = settings
        self._factory = chat_factory
        self._chat: ChatLike | None = None
        self.image_prompt: str | None = None  # from the last reply when ``create_image`` is on
        self._thread = False  # the turn in progress asks for an X thread

    def _ask(self) -> ChatLike:
        """The chat, created (with its system prompt) on first use."""
        if self._chat is None:
            self._chat = (self._factory or default_chat)(self.settings)
            self._chat.set_system_message(build_system(self.settings))
        return self._chat

    def _reminder(self) -> str:
        """Per-turn format reminder (models drift in long chats)."""
        blocks = ", ".join(_marker(p, lang) for p, lang in _slots(self.settings))
        extra = ", ===IMAGE===" if self.settings.create_image else ""
        x_mode = thread_rules(self.settings) if self._thread else "Every X block is a single post, not a thread."  # noqa: E501
        return f"Reply with exactly these blocks: {blocks}{extra}. {x_mode}"

    def _draft(self, parsed: list[tuple[str, str | None, str]]) -> list[Draft]:
        """Measure and validate parsed posts."""
        from mediaguru.platforms import build  # noqa: PLC0415
        from mediaguru.platforms.x import x_weighted_length  # noqa: PLC0415

        limits = _limits(self.settings)
        drafts = []
        for platform, language, raw in parsed:
            text = place_links(raw)
            if platform == "x" and self._thread:
                tweets = tuple(place_links(t) for t in split_tweets(raw))
                problems = tuple(
                    f"tweet {i}: {msg}"
                    for i, tweet in enumerate(tweets, 1)
                    for msg in build(platform, self.settings).validate(Post(text=tweet))
                )
                if len(tweets) < 2:
                    problems = (f"a thread needs at least 2 tweets separated by a '{THREAD_SEPARATOR}' line", *problems)  # noqa: E501
                length = max((x_weighted_length(t) for t in tweets), default=0)
                drafts.append(
                    Draft(
                        platform,
                        language,
                        f"\n{THREAD_SEPARATOR}\n".join(tweets),
                        length,
                        limits[platform],
                        problems,
                        tweets,
                    )
                )
                continue
            length = x_weighted_length(text) if platform == "x" else len(text)
            problems = tuple(build(platform, self.settings).validate(Post(text=text)))
            drafts.append(Draft(platform, language, text, length, limits[platform], problems))
        return drafts

    async def adraft(self, instruction: str, *, thread: bool = False) -> list[Draft]:
        """Create (or revise, on later turns) the posts for ``instruction``.

        Args:
            instruction: What to write about, or how to change the previous drafts.
            thread: Draft the X post as a thread (``[llm] x_thread_prompt``) instead of one post (``x_prompt``).

        Returns:
            One draft per platform and language; over-limit ones are shortened (by the author, then by the shared fit
            step of :mod:`mediaguru.fitting`), and flagged when that fails, never cut.

        Raises:
            ValidationError: Empty instruction or a model reply that does not follow the format.
            ConfigError: The LLM could not be set up.
        """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
        if not instruction.strip():
            raise ValidationError("instruction must not be empty")  # noqa: TRY003
        chat = self._ask()
        self._thread = thread and "x" in self.settings.platforms
        reply = await _say(chat, f"{instruction.strip()}\n\n{self._reminder()}")
        drafts = await self._fit(chat, reply)
        if self.settings.proofreader:
            drafts = await self._proofread(chat, drafts)
        if self.settings.translator and len(self.settings.languages) > 1:
            drafts = await self._translate_review(chat, drafts)
        if any(not d.ok for d in drafts):
            from mediaguru.fitting import fit_drafts  # noqa: PLC0415  (fitting imports this module)

            drafts = list((await fit_drafts(self.settings, drafts, chat_factory=self._factory)).drafts)
        return drafts

    def remeasure(self, drafts: Sequence[Draft]) -> list[Draft]:
        """Rebuild saved drafts with the current limits, link placement and validation (no LLM).

        Args:
            drafts: Drafts as they were saved (a thread keeps its ``---`` separated text).

        Returns:
            One fresh draft per input, in the same order.
        """
        self._thread = any(d.thread for d in drafts)
        return self._draft([(d.platform, d.language, d.text) for d in drafts])

    async def areview(self, drafts: Sequence[Draft]) -> ReviewOutcome:
        """Check saved drafts against the current system prompt with one chat turn, and fix them if they do not comply.

        The model is asked for exactly the posts given (their own platform and language slots), so a post that holds
        only some of the platform/language combinations is reviewed as it is. The fix is published unattended later,
        so it is discarded unless every draft is publishable (an over-limit fix is not shortened), keeps exactly its
        own links and, for a single X post, stays a single post.

        Args:
            drafts: Drafts as they were saved.

        Returns:
            The verdict and the drafts: ``no_issues`` (the model found nothing) and ``discarded`` (the fix was
            refused) carry the remeasured ``drafts``; ``fixed`` carries the corrected drafts, all publishable.
            ``image_prompt`` is left as it was.

        Raises:
            ValidationError: The model reply is empty or does not follow the format.
            ConfigError: The LLM could not be set up or the request failed.
        """  # noqa: DOC502, E501
        measured = self.remeasure(drafts)
        blocks = "\n\n".join(f"{_marker(d.platform, d.language)}\n{d.text}" for d in measured)
        known = "; ".join(
            f"{d.platform}{f'/{d.language}' if d.language else ''}: {p}" for d in measured for p in d.problems
        )
        prompt = f"{REVIEW_INSTRUCTION}\n\n{blocks}\n\n"
        if known:
            prompt += f"Known problems: {known}\n\n"
        wanted = ", ".join(_marker(d.platform, d.language) for d in measured)
        x_mode = thread_rules(self.settings) if self._thread else "Every X block is a single post, not a thread."  # noqa: E501
        prompt += f"If you change anything, reply with exactly these blocks: {wanted}. {x_mode} Otherwise reply with exactly: {NO_ISSUES}"  # noqa: E501
        reply = (await _say(self._ask(), prompt)).strip()
        if not reply:
            raise ValidationError("empty model reply")  # noqa: TRY003
        if reply.upper().rstrip(".! ") == NO_ISSUES:
            return ReviewOutcome(measured, "no_issues")
        found = _blocks(reply)
        parsed: list[tuple[str, str | None, str]] = []
        for d in measured:
            text = found.get((d.platform, d.language))
            label = f"{d.platform.upper()}{f' ({d.language})' if d.language else ''}"
            if text is None:
                raise ValidationError(f"model reply is missing the {label} post")  # noqa: TRY003
            if not text:
                raise ValidationError(f"model reply has an empty {label} post")  # noqa: TRY003
            parsed.append((d.platform, d.language, text))
        fixed = self._draft(parsed)
        why = _unsafe_fix(drafts, fixed)
        if why:
            logger.warning("the review fix was discarded (%s); keeping the saved drafts", why)
            return ReviewOutcome(measured, "discarded")
        return ReviewOutcome(fixed, "fixed")

    async def _fit(self, chat: ChatLike, reply: str) -> list[Draft]:
        """Parse a model reply into drafts; over-limit ones get one shorten request, then stay flagged.

        Raises:
            ValidationError: The reply does not follow the format.
        """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
        languages, platforms = self.settings.languages, _platforms(self.settings)
        drafts = self._draft(parse_reply(reply, platforms, languages))
        self.image_prompt = parse_image_prompt(reply)
        too_long = [d for d in drafts if not d.ok]
        if too_long:
            logger.info("%d draft(s) over the limit; asking the model to shorten", len(too_long))
            listing = "; ".join(
                f"{d.platform}{f'/{d.language}' if d.language else ''}: {d.length} > {d.limit}"
                for d in too_long  # noqa: E501
            )
            retry = (
                f"These posts are over their limit ({listing}). Rewrite them shorter, keeping the message and the "  # noqa: E501
                f"emoji style, and send ALL posts again. {self._reminder()}"
            )
            try:
                again = await _say(chat, retry)
                drafts = self._draft(parse_reply(again, platforms, languages))
                self.image_prompt = parse_image_prompt(again) or self.image_prompt
            except (ValidationError, ConfigError):
                logger.warning("shortened reply was unusable; keeping the first drafts (flagged)")
        return drafts

    def _reviewer_system(self, platform: str) -> str:
        """The reviewer's system prompt: persona, the platform's own style brief, the reply format."""  # noqa: E501
        s = self.settings
        if platform == "linkedin":
            brief = s.linkedin_prompt or DEFAULT_LINKEDIN_PROMPT
        elif self._thread:
            brief = s.x_thread_prompt or DEFAULT_X_THREAD_PROMPT
        else:
            brief = s.x_prompt or DEFAULT_X_PROMPT
        limit = _limits(s)[platform]
        return (
            f"{s.proofreader_prompt or DEFAULT_PROOFREADER_PROMPT}\n\nThe post is written for "
            f"{'LinkedIn' if platform == 'linkedin' else 'X'} under this brief (judge fitness for it, but your job is "  # noqa: E501
            f"substance, not style): {brief} Hard limit: {limit} characters.\n\n{_PROOFREADER_FORMAT}"  # noqa: E501
        )

    async def _review(self, platform: str, drafts: Sequence[Draft]) -> str | None:
        """The reviewer's critique of one platform's drafts; None when it found nothing or could not run."""  # noqa: E501
        body = "\n\n".join(f"--- {d.language or 'post'} ---\n{_render(d)}" for d in drafts)
        try:
            chat = (self._factory or default_chat)(self.settings)
            chat.set_system_message(self._reviewer_system(platform))
            critique = (await _say(chat, f"Review this draft:\n\n{body}")).strip()
        except ConfigError:
            logger.warning("the proofreader is unavailable for %s; keeping the first drafts", platform)
            return None
        if not critique or critique.upper().rstrip(".! ") == NO_ISSUES:
            return None
        return critique

    async def _proofread(self, chat: ChatLike, drafts: list[Draft]) -> list[Draft]:
        """One adversarial review round: critique each platform's drafts, then have the author revise them.

        The first drafts are kept when the reviewer finds nothing, when it or the revision fails, or when the
        revision no longer fits the platform limits while the first drafts did.
        """  # noqa: E501
        platforms = _platforms(self.settings)
        critiques = await asyncio.gather(*(self._review(p, [d for d in drafts if d.platform == p]) for p in platforms))  # noqa: E501
        notes = {p: c for p, c in zip(platforms, critiques, strict=True) if c}
        if not notes:
            logger.info("proofreader: no issues found")
            return drafts
        logger.info("proofreader: issues found for %s; asking for a revision", ", ".join(notes))
        review = "\n\n".join(
            f"Critique of the {'LinkedIn' if p == 'linkedin' else 'X'} post(s):\n{c}" for p, c in notes.items()
        )
        prompt = (
            "An adversarial reviewer (a journal editor with a risk manager's cynicism) critiqued your drafts.\n\n"  # noqa: E501
            f"{review}\n\nRevise the posts to fix every valid point: correct or remove unsupported or wrong claims, "  # noqa: E501
            "keep what is sound, keep the style, the language(s) and the limits, and do not mention the review. "  # noqa: E501
            f"Send ALL posts again. {self._reminder()}"
        )
        return await self._revise(chat, drafts, prompt)

    def _translator_system(self, platform: str, language: str) -> str:
        """The translation reviewer's system prompt: persona, the target language and platform, the limit, the format.

        The limit paragraph is appended by code, so it holds whatever ``translator_prompt`` says.
        """  # noqa: E501
        s = self.settings
        limit = _limits(s)[platform]
        if platform == "x":
            counting = " On X an emoji counts as 2 characters and any URL as 23."
            if self._thread:
                counting += f" The X post is a thread: the limit of {limit} applies to EACH tweet on its own."
        else:
            counting = ""
        return (
            f"{s.translator_prompt or DEFAULT_TRANSLATOR_PROMPT}\n\nThe target language is {language}; the original "
            f"language is {s.languages[0]}. The post is for {'LinkedIn' if platform == 'linkedin' else 'X'}.\n\n"
            f"HARD LIMIT, never exceeded: {limit} characters.{counting} Every replacement you propose must keep the "
            "whole post within the limit: a fix that would make it longer than the limit must be shortened or "
            f"omitted.\n\n{_TRANSLATOR_FORMAT}"
        )

    async def _review_translation(self, original: Draft, localized: Draft) -> str | None:
        """The translation reviewer's critique of one localized post; None when it found nothing or could not run."""  # noqa: E501
        try:
            chat = (self._factory or default_chat)(self.settings)
            chat.set_system_message(self._translator_system(localized.platform, localized.language or ""))
            prompt = (
                f"Original ({original.language}) [{original.length} of {original.limit} characters]:\n"
                f"{_render(original)}\n\n"
                f"Version to review ({localized.language}) [{localized.length} of {localized.limit} characters]:\n"
                f"{_render(localized)}"
            )
            critique = (await _say(chat, prompt)).strip()
        except ConfigError:
            logger.warning(
                "the translator reviewer is unavailable for %s/%s; keeping the drafts",
                localized.platform,
                localized.language,
            )
            return None
        if not critique or critique.upper().rstrip(".! ") == NO_ISSUES:
            return None
        return critique

    async def _translate_review(self, chat: ChatLike, drafts: list[Draft]) -> list[Draft]:
        """One translation review round: critique every localized post against the primary-language one, then revise.

        Same safeguards as :meth:`_proofread`: the drafts are kept when nothing is found, when the reviewer or the
        revision fails, or when the revision no longer fits the platform limits while the drafts did.
        """  # noqa: E501
        primary = self.settings.languages[0]
        originals = {d.platform: d for d in drafts if d.language == primary}
        pairs = [(originals[d.platform], d) for d in drafts if d.language != primary and d.platform in originals]
        critiques = await asyncio.gather(*(self._review_translation(o, d) for o, d in pairs))
        notes = [(d, c) for (_, d), c in zip(pairs, critiques, strict=True) if c]
        if not notes:
            logger.info("translator reviewer: no issues found")
            return drafts
        logger.info("translator reviewer: issues found in %d post(s); asking for a revision", len(notes))
        review = "\n\n".join(
            f"Critique of the {'LinkedIn' if d.platform == 'linkedin' else 'X'} {d.language} post:\n{c}"
            for d, c in notes
        )
        involved = {d.platform for d, _ in notes}
        limits = _limits(self.settings)
        named = ", ".join(f"{'LinkedIn' if p == 'linkedin' else 'X'} {limits[p]} characters" for p in sorted(involved))
        if "x" in involved:
            named += "; on X an emoji counts 2 and a URL 23" + (
                "; every tweet of a thread within the X limit" if self._thread else ""
            )  # noqa: E501
        prompt = (
            f"A translation editor compared your localized posts with the {primary} originals.\n\n{review}\n\n"
            f"Revise only the localized posts to fix every valid point, so that each reads as if a native expert "
            f"had written it, with the technical terminology intact. Keep the {primary} originals, the facts and "
            f"the style, and do not mention the review. Hard limits: {named}. No localized post may exceed its "
            f"limit, so shorten a wording rather than lengthen it. Send ALL posts again. {self._reminder()}"
        )
        return await self._revise(chat, drafts, prompt)

    async def _revise(self, chat: ChatLike, drafts: list[Draft], prompt: str) -> list[Draft]:
        """Send a revision request to the author chat; keep ``drafts`` when the result is unusable or no longer fits."""  # noqa: E501
        previous_image = self.image_prompt
        try:
            revised = await self._fit(chat, await _say(chat, prompt))
        except (ValidationError, ConfigError):
            logger.warning("the revision was unusable; keeping the first drafts")
            self.image_prompt = previous_image
            return drafts
        if all(d.ok for d in drafts) and not all(d.ok for d in revised):
            logger.warning("the revision does not fit the platform limits; keeping the first drafts")
            self.image_prompt = previous_image
            return drafts
        return revised


def draft(
    settings: Settings,
    instruction: str,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
    *,
    thread: bool = False,
) -> list[Draft]:
    """One-shot synchronous drafting.

    Args:
        settings: Loaded settings.
        instruction: What to write about.
        chat_factory: Builds the chat (default :func:`default_chat`).
        thread: Draft the X post as a thread.

    Returns:
        See :meth:`DraftSession.adraft`.
    """
    return asyncio.run(DraftSession(settings, chat_factory).adraft(instruction, thread=thread))
