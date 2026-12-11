"""``CommonTopicPost``: pick one of the configured common topics at random and post about it.

Started from ``mediaguru chat`` with ``/common_topic`` (there is deliberately no CLI command for it). The topics are
``[llm] common_topics`` in ``config.toml``: one string, topics separated by ``;``. The post itself is drafted by the
same LLM machinery as ``mediaguru chat`` (one post per platform and language, LinkedIn within 3000 characters, X within
the account's tier) and published once confirmed.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field

from mediaguru.client import MediaGuru
from mediaguru.drafting import ChatLike, Draft, DraftSession, _say, default_chat, ensure_valid
from mediaguru.errors import ConfigError
from mediaguru.models import PostResult
from mediaguru.pipelines.publishing import PostImage, publish_drafts, try_make_image

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CommonTopicRun:
    """What one run produced.

    Attributes:
        topic: The topic that was picked.
        drafts: The posts written about it.
        published: True when at least one platform accepted a post.
        results: Per draft, what each platform answered (empty until published).
        trend: What the web search found trending on the topic (None when ``trend`` was off).
    """

    topic: str
    drafts: list[Draft]
    published: bool = False
    results: list[tuple[Draft, list[PostResult]]] = field(default_factory=list)
    trend: str | None = None


class CommonTopicPost:
    """Service: pick a random common topic, draft a post about it and publish it."""

    def __init__(
        self,
        mg: MediaGuru,
        *,
        chat_factory: Callable[[object], ChatLike] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        """Bind the service to a client.

        Args:
            mg: The client that publishes (its settings hold the topics, platforms, languages, tier and LLM).
            chat_factory: Builds an LLM chat from the settings (default: ``pyllmrouter``; tests inject a fake).
            rng: Random source for the topic choice (default: a fresh ``random.Random``; tests seed it).
        """
        self.mg = mg
        self.settings = mg.settings
        self._factory = chat_factory or default_chat
        self._rng = rng or random.Random()  # noqa: S311  (not security related)

    def pick(self) -> str:
        """One of ``[llm] common_topics``, chosen at random.

        Returns:
            The topic.

        Raises:
            ConfigError: No topics are configured.
        """
        topics = self.settings.common_topics
        if not topics:
            raise ConfigError('no topics to post about: set [llm] common_topics = "topic one;topic two" in config.toml')  # noqa: TRY003
        return self._rng.choice(topics)

    async def trending(self, topic: str) -> str:
        """Search the web for what is trending right now on ``topic``.

        Args:
            topic: The selected topic.

        Returns:
            The most trending subject on the topic and the key facts about it, as the model summarised them.

        Raises:
            ConfigError: The LLM is unavailable or the search failed.
        """  # ruff: ignore[docstring-extraneous-exception]
        chat = self._factory(self.settings)
        chat.web_search = True  # type: ignore[attr-defined]  # pyllmrouter: the model searches the web this session
        chat.set_system_message(
            "You are a research assistant. Use the web search to find current information; never invent facts."
        )
        return (
            await _say(
                chat,
                f"Search the web for the single most trending subject right now within this topic: {topic}. "
                "Reply with the subject on the first line, then 3 to 6 short lines with the key, verifiable facts "
                "and why it is trending. No introduction.",
            )
        ).strip()

    async def draft(self, topic: str, *, thread: bool = False, trend: str | None = None) -> list[Draft]:
        """One post per platform and language about ``topic``.

        Args:
            topic: What to write about.
            thread: Draft the X post as a thread.
            trend: The trending subject found by :meth:`trending`; when set, the post is about it, not the bare topic.

        Returns:
            The drafts, every one publishable.

        Raises:
            ValidationError: A draft cannot be made to fit its platform (nothing is published).
            ConfigError: The LLM is unavailable.
        """  # ruff: ignore[docstring-extraneous-exception]
        if trend:
            instruction = (
                f"Write a post about what is trending right now on the topic '{topic}'. Base it only on this "
                f"research:\n{trend}\n\nGive a clear, useful point of view that gets people talking; do not "
                "mention the research step or that the topic was chosen at random."
            )
        else:
            instruction = (
                f"Write a post about this topic: {topic}. Give a clear, useful point of view that gets people "
                "talking; do not mention that the topic was chosen at random."
            )
        session = DraftSession(self.settings, chat_factory=self._factory)  # type: ignore[arg-type]
        return ensure_valid(await session.adraft(instruction, thread=thread))

    async def prepare(self, *, thread: bool = False, trend: bool = False) -> CommonTopicRun:
        """Pick a topic and draft its posts (nothing is published).

        Args:
            thread: Draft the X post as a thread.
            trend: Web-search the most trending subject on the topic and write about it.

        Returns:
            The run, ready for :meth:`publish`.
        """
        topic = self.pick()
        logger.info("common topic: %s", topic)
        found = await self.trending(topic) if trend else None
        return CommonTopicRun(topic, await self.draft(topic, thread=thread, trend=found), trend=found)

    async def publish(
        self,
        run: CommonTopicRun,
        *,
        dry_run: bool = False,
        confirm: Callable[[CommonTopicRun], bool] | None = None,
        image: PostImage | None = None,
    ) -> CommonTopicRun:
        """Publish the drafts.

        Args:
            run: The prepared run.
            dry_run: Validate against the platforms and send nothing.
            confirm: Asked once before sending; returning False publishes nothing.
            image: Attached to every post.

        Returns:
            The run with ``results`` (and ``published``) filled in.
        """
        if not dry_run and confirm is not None and not confirm(run):
            return run
        results = await publish_drafts(self.mg, run.drafts, dry_run=dry_run, image=image)
        accepted = not dry_run and any(r.ok for _, answers in results for r in answers)
        return CommonTopicRun(run.topic, run.drafts, accepted, results, run.trend)

    async def arun(
        self,
        *,
        dry_run: bool = False,
        thread: bool = False,
        trend: bool = False,
        with_image: bool = False,
        confirm: Callable[[CommonTopicRun], bool] | None = None,
    ) -> CommonTopicRun:
        """The whole pipeline: :meth:`prepare` then :meth:`publish`.

        Args:
            dry_run: Stop short of sending.
            thread: Draft the X post as a thread.
            trend: Write about the most trending subject on the topic (web search).
            with_image: Attach one generated image to every post when ``[llm] image`` is on (a failure to make it
                does not stop the post; a dry run makes none).
            confirm: Asked once before sending.

        Returns:
            The finished run.
        """
        run = await self.prepare(thread=thread, trend=trend)
        image = await try_make_image(self.settings, run.drafts) if with_image and not dry_run else None
        return await self.publish(run, dry_run=dry_run, confirm=confirm, image=image)
