"""``CommonTopicPost``: pick one of the configured common topics at random and post about it.

Started from ``mediaguru chat`` with ``/common_topic`` (there is deliberately no CLI command for it). The topics are
``[llm] common_topics`` in ``mediaguru.toml``: one string, topics separated by ``;``. The post itself is drafted by the
same LLM machinery as ``mediaguru chat`` (one post per platform and language, LinkedIn within 3000 characters, X within
the account's tier) and published once confirmed.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field

from mediaguru.client import MediaGuru
from mediaguru.drafting import ChatLike, Draft, DraftSession, default_chat, ensure_valid
from mediaguru.errors import ConfigError
from mediaguru.models import PostResult
from mediaguru.pipelines.publishing import publish_drafts

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CommonTopicRun:
    """What one run produced.

    Attributes:
        topic: The topic that was picked.
        drafts: The posts written about it.
        published: True when at least one platform accepted a post.
        results: Per draft, what each platform answered (empty until published).
    """

    topic: str
    drafts: list[Draft]
    published: bool = False
    results: list[tuple[Draft, list[PostResult]]] = field(default_factory=list)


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
            raise ConfigError(
                'no topics to post about: set [llm] common_topics = "topic one;topic two" in mediaguru.toml'
            )  # noqa: TRY003
        return self._rng.choice(topics)

    async def draft(self, topic: str, *, thread: bool = False) -> list[Draft]:
        """One post per platform and language about ``topic``.

        Args:
            topic: What to write about.
            thread: Draft the X post as a thread.

        Returns:
            The drafts, every one publishable.

        Raises:
            ValidationError: A draft cannot be made to fit its platform (nothing is published).
            ConfigError: The LLM is unavailable.
        """  # ruff: ignore[docstring-extraneous-exception]
        instruction = (
            f"Write a post about this topic: {topic}. Give a clear, useful point of view that gets people "
            "talking; do not mention that the topic was chosen at random."
        )
        session = DraftSession(self.settings, chat_factory=self._factory)  # type: ignore[arg-type]
        return ensure_valid(await session.adraft(instruction, thread=thread))

    async def prepare(self, *, thread: bool = False) -> CommonTopicRun:
        """Pick a topic and draft its posts (nothing is published).

        Args:
            thread: Draft the X post as a thread.

        Returns:
            The run, ready for :meth:`publish`.
        """
        topic = self.pick()
        logger.info("common topic: %s", topic)
        return CommonTopicRun(topic, await self.draft(topic, thread=thread))

    async def publish(
        self, run: CommonTopicRun, *, dry_run: bool = False, confirm: Callable[[CommonTopicRun], bool] | None = None
    ) -> CommonTopicRun:
        """Publish the drafts.

        Args:
            run: The prepared run.
            dry_run: Validate against the platforms and send nothing.
            confirm: Asked once before sending; returning False publishes nothing.

        Returns:
            The run with ``results`` (and ``published``) filled in.
        """
        if not dry_run and confirm is not None and not confirm(run):
            return run
        results = await publish_drafts(self.mg, run.drafts, dry_run=dry_run)
        accepted = not dry_run and any(r.ok for _, answers in results for r in answers)
        return CommonTopicRun(run.topic, run.drafts, accepted, results)

    async def arun(
        self,
        *,
        dry_run: bool = False,
        thread: bool = False,
        confirm: Callable[[CommonTopicRun], bool] | None = None,
    ) -> CommonTopicRun:
        """The whole pipeline: :meth:`prepare` then :meth:`publish`.

        Args:
            dry_run: Stop short of sending.
            thread: Draft the X post as a thread.
            confirm: Asked once before sending.

        Returns:
            The finished run.
        """
        return await self.publish(await self.prepare(thread=thread), dry_run=dry_run, confirm=confirm)
