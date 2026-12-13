"""``SchedulerPost``: draft and save the posts of the next few days, to be published later by ``run_scheduler``.

Started with ``/scheduler DAYS`` in ``mediaguru chat`` or ``mediaguru scheduler DAYS`` (an optional ``--dry-run``,
``--yes`` and ``--thread``). ``scheduler`` in ``config.toml`` lists what to post and at which local
time of day (see :class:`~mediaguru.config.ScheduleEntry`). For ``DAYS`` days, counting today, every entry becomes one
scheduled post; an entry whose time has already passed today is ignored. Nothing waits: each post is drafted at once
with the chat command's pipeline (``/write SUBJECT``; ``/arxiv [LINK]``,
:class:`~mediaguru.pipelines.arxiv.ArxivResumePost`; ``/resume LINK``,
:class:`~mediaguru.pipelines.link_resume.LinkResumePost`; ``/common_topic [trend]``,
:class:`~mediaguru.pipelines.common_topic.CommonTopicPost`; ``/github URI | trend [SUBJECTS]``,
:class:`~mediaguru.pipelines.github.GithubPost`) **without asking for confirmation**, and saved with its due time in
:class:`~mediaguru.scheduled_posts.ScheduledStore` (``<data_dir>/scheduled``). Nothing is published here:
``mediaguru run_scheduler`` publishes each saved post when its time comes.
When ``[llm] image`` is on, one image is generated for each post and saved with it; if it cannot be made, the post is
saved without it. The paper of an ``/arxiv`` post and the repository of a ``/github`` post are blacklisted as soon as
the post is saved, so a later entry does not pick them again.

One failing post is logged and reported, never the end of the schedule. A dry run (``dry_run=True``) saves nothing
and blacklists nothing: every post is drafted and validated against the platforms, and nothing is sent.
"""

from __future__ import annotations

import importlib.util
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from mediaguru.client import MediaGuru
from mediaguru.config import ScheduleEntry, split_post
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError, MediaGuruError, ValidationError
from mediaguru.models import PostResult
from mediaguru.scheduled_posts import SavedPost, ScheduledStore

logger = logging.getLogger(__name__)

MAX_DAYS = 31


@dataclass(frozen=True, slots=True)
class Prepared:
    """What a scheduled command drafted, ready to be saved.

    Attributes:
        subject: What the post is about (shown by ``scheduled_list``).
        drafts: One draft per platform and language.
        after_save: Called once the post is saved (``/arxiv``, ``/github``: blacklist the paper or repository).
    """

    subject: str
    drafts: list[Draft]
    after_save: Callable[[], None] | None = None


Runner = Callable[[bool], Awaitable[Prepared]]  # (thread) -> the drafted post


@dataclass(frozen=True, slots=True)
class ScheduledPost:
    """One post of the plan.

    Attributes:
        when: Local date and time it is due.
        post: The chat command line to run (``/write SUBJECT``, ``/arxiv [LINK]``, ``/resume LINK``,
            ``/common_topic [trend]``, ``/github URI | trend [SUBJECTS]``).
    """

    when: datetime
    post: str

    @property
    def command(self) -> str:
        """The chat command alone (``/write``, ``/arxiv``, ``/resume``, ``/common_topic`` or ``/github``)."""
        return split_post(self.post)[0]


@dataclass(frozen=True, slots=True)
class ScheduledResult:
    """What became of one scheduled post.

    Attributes:
        item: The scheduled post.
        saved: The post as saved on disk (None on a dry run or when it failed).
        results: Dry run only: per draft, what each platform answered to the validation.
        error: Why it was not saved (or, on a dry run, not validated).
        warning: A problem after saving (the blacklist could not be written); the post is saved.
    """

    item: ScheduledPost
    saved: SavedPost | None = None
    results: list[tuple[Draft, list[PostResult]]] = field(default_factory=list)
    error: str | None = None
    warning: str | None = None

    @property
    def ok(self) -> bool:
        """True when the post was saved (dry run: every platform validated it) and nothing was left half done."""
        if self.error is not None or self.warning is not None:
            return False
        if self.saved is not None:
            return True
        answers = [r for _, rs in self.results for r in rs]
        return bool(answers) and all(r.ok for r in answers)


@dataclass(frozen=True, slots=True)
class SchedulerRun:
    """A whole schedule.

    Attributes:
        plan: What was scheduled.
        results: What happened to each post, in order (shorter than ``plan`` when the run was cancelled).
    """

    plan: list[ScheduledPost]
    results: list[ScheduledResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when every scheduled post was saved (dry run: validated); an empty plan is fine."""
        return len(self.results) == len(self.plan) and all(r.ok for r in self.results)


class SchedulerPost:
    """Service: plan the posts of the next days from ``scheduler``, draft each one now and save it for later."""

    def __init__(
        self,
        mg: MediaGuru,
        *,
        schedule: Sequence[ScheduleEntry] | None = None,
        runners: Mapping[str, Runner] | None = None,
        now: Callable[[], datetime] = datetime.now,
        store: ScheduledStore | None = None,
    ) -> None:
        """Bind the service to a client.

        Args:
            mg: The client (its settings hold the schedule; it only validates, on a dry run).
            schedule: What to post and when (default: the ``scheduler`` setting; ``mediaguru scheduler --input`` gives a
                file's).
            runners: How to draft each ``post``: ``(thread) -> Prepared``, keyed by the whole ``post`` line or, when
                that is absent, by its command (``/write``). Default: the real pipelines.
            now: The local clock (tests inject one).
            store: Where the posts are saved (default: ``ScheduledStore(settings.data_dir)``).
        """
        self.mg = mg
        self.settings = mg.settings
        entries = schedule if schedule is not None else self.settings.scheduler
        self._schedule = tuple(sorted(entries, key=lambda e: e.hour))
        self._runners = runners
        self._now = now
        self.store = store if store is not None else ScheduledStore(self.settings.data_dir)

    def plan(self, days: int) -> list[ScheduledPost]:
        """The posts of the next ``days`` days, today included, in time order, after the posts already waiting.

        New posts are appended: nothing is planned at or before the time of the last post saved on disk, so running
        the scheduler again never doubles up a slot. When the last waiting post is later than now, the days are
        counted from its day (or from the next day when none of that day's entries is left).

        Args:
            days: How many days to schedule (1 = today only), from 1 to :data:`MAX_DAYS`.

        Returns:
            One post per ``scheduler`` entry and day; entries that are not after now and after the last waiting post
            are left out.

        Raises:
            ValidationError: ``days`` is not a whole number from 1 to :data:`MAX_DAYS`.
            ConfigError: ``scheduler`` is empty, or a scheduled command cannot run here (``/common_topic`` without
                ``common_topics``, ``/arxiv`` without the ``arxiv`` extra): better to know now than at every hour.
        """  # ruff: ignore[docstring-extraneous-exception]
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
            raise ValidationError(f"days must be a whole number from 1 to {MAX_DAYS}, got {days!r}")  # noqa: TRY003
        if not self._schedule:
            raise ConfigError(  # noqa: TRY003
                'nothing to schedule: set scheduler = \'[{"hour": "07:00", "post": "/common_topic"}]\' '
                "in config.toml (or give a file with --input)"
            )
        self._check_prerequisites()
        now = self._now()
        waiting = [p.when for p in self.store.pending()]
        after = max([now, *waiting])  # entries must come after this moment
        first = after.date() if after > now else now.date()
        if after > now and not any(datetime.combine(first, e.hour) > after for e in self._schedule):
            first += timedelta(days=1)  # nothing is left of the last waiting post's day
        return [
            ScheduledPost(when, entry.post)
            for offset in range(days)
            for entry in self._schedule
            if (when := datetime.combine(first + timedelta(days=offset), entry.hour)) > after
        ]

    def _check_prerequisites(self) -> None:
        """Refuse a schedule whose commands cannot run (with injected runners nothing is checked)."""
        if self._runners is not None:
            return
        posts = {split_post(e.post)[0] for e in self._schedule}
        if "/common_topic" in posts and not self.settings.common_topics:
            raise ConfigError(
                'the schedule has /common_topic but common_topics is empty: set [llm] common_topics = "a;b"'
            )  # noqa: TRY003
        if "/arxiv" in posts and any(importlib.util.find_spec(m) is None for m in ("defusedxml", "pypdf")):
            raise ConfigError('the schedule has /arxiv, which needs: pip install "mediaguru[arxiv]"')  # noqa: TRY003

    def _runner(self, post: str) -> Runner:
        """How to draft a ``post`` command with its pipeline (nothing is published)."""
        command, argument = split_post(post)
        if self._runners is not None:
            return self._runners[post] if post in self._runners else self._runners[command]
        mg = self.mg

        async def write(thread: bool) -> Prepared:  # noqa: FBT001
            from mediaguru.drafting import DraftSession, ensure_valid  # noqa: PLC0415

            return Prepared(argument, ensure_valid(await DraftSession(mg.settings).adraft(argument, thread=thread)))

        async def common_topic(thread: bool) -> Prepared:  # noqa: FBT001
            from mediaguru.pipelines.common_topic import CommonTopicPost  # noqa: PLC0415

            run = await CommonTopicPost(mg).prepare(thread=thread, trend=argument == "trend")
            return Prepared(run.topic, run.drafts)

        async def resume(thread: bool) -> Prepared:  # noqa: FBT001
            from mediaguru.pipelines.link_resume import LinkResumePost  # noqa: PLC0415

            run = await LinkResumePost(mg).prepare(argument, thread=thread)
            return Prepared(run.document.title or run.document.link, run.drafts)

        async def github(thread: bool) -> Prepared:  # noqa: FBT001
            from mediaguru.pipelines.github import GithubPost, parse_target  # noqa: PLC0415

            trend, target = parse_target(argument)
            service = GithubPost(mg)
            run = await service.prepare(target, trend=trend, thread=thread)
            return Prepared(run.repo.full_name, run.drafts, lambda: service.blacklist.add(run.repo))

        async def arxiv(thread: bool) -> Prepared:  # noqa: ARG001, FBT001
            try:
                from mediaguru.pipelines.arxiv import ArxivResumePost  # noqa: PLC0415
            except ImportError as exc:
                raise ConfigError('/arxiv needs: pip install "mediaguru[arxiv]"') from exc  # noqa: TRY003

            service = ArxivResumePost(mg)
            run = await service.prepare(argument or None)
            return Prepared(run.article.title, run.drafts, lambda: service.blacklist.add(run.article))

        return {"/write": write, "/common_topic": common_topic, "/resume": resume, "/arxiv": arxiv, "/github": github}[
            command
        ]

    async def run_one(self, item: ScheduledPost, *, dry_run: bool = False, thread: bool = False) -> ScheduledResult:
        """Draft one scheduled post now and save it (dry run: validate it); a failure is returned, never raised.

        Args:
            item: The scheduled post.
            dry_run: Validate the drafts against the platforms; save, send and blacklist nothing.
            thread: Draft the X post as a thread.

        Returns:
            What happened.
        """
        from mediaguru.pipelines.publishing import publish_drafts, try_make_image  # noqa: PLC0415

        try:
            prepared = await self._runner(item.post)(thread)
            if dry_run:
                return ScheduledResult(item, results=await publish_drafts(self.mg, prepared.drafts, dry_run=True))
            image = await try_make_image(self.settings, prepared.drafts) if self.settings.create_image else None
            saved = self.store.add(
                item.when,
                prepared.subject,
                prepared.drafts,
                image=image.path if image else None,
                alt=image.alt if image else None,
            )
        except MediaGuruError as exc:
            logger.warning("scheduled %s at %s failed: %s", item.post, item.when, exc)
            return ScheduledResult(item, error=str(exc))
        except Exception as exc:  # noqa: BLE001  (an unexpected bug in one post must not end the schedule)
            logger.exception("scheduled %s at %s crashed", item.post, item.when)
            return ScheduledResult(item, error=f"{type(exc).__name__}: {exc}")
        return ScheduledResult(item, saved, warning=self._after_save(item, prepared))

    @staticmethod
    def _after_save(item: ScheduledPost, prepared: Prepared) -> str | None:
        """Run ``prepared.after_save``; what it raises is the warning returned (the post is saved either way)."""
        if prepared.after_save is None:
            return None
        try:
            prepared.after_save()
        except Exception as exc:  # noqa: BLE001  (the post is already saved: a stale blacklist is a warning)
            logger.warning("scheduled %s at %s was saved but: %s", item.post, item.when, exc)
            return str(exc)
        return None

    async def arun(
        self,
        days: int,
        *,
        plan: Sequence[ScheduledPost] | None = None,
        dry_run: bool = False,
        thread: bool = False,
        on_start: Callable[[ScheduledPost], None] | None = None,
        on_result: Callable[[ScheduledResult], None] | None = None,
    ) -> SchedulerRun:
        """Plan ``days`` days, then draft and save every post now, one after the other (nothing waits).

        After an ``/arxiv`` post whose blacklist could not be written, the remaining ``/arxiv`` posts without a link
        are skipped: they would pick the same paper again.

        Args:
            days: How many days to schedule, today included.
            plan: The plan to run, when the caller already computed (and showed) it with :meth:`plan`; ``days`` is
                then only validated. Default: plan now.
            dry_run: Save nothing: every post is only drafted and validated.
            thread: Draft the X posts as threads.
            on_start: Called just before a post is drafted (progress display); an exception in it is logged, not
                raised.
            on_result: Called after each post (progress display); an exception in it is logged, not raised.

        Returns:
            The plan and what happened to each post. On cancellation (``asyncio.CancelledError``,
            ``KeyboardInterrupt``) the exception propagates; the posts already saved stay saved and were reported to
            ``on_result``.

        Raises:
            ValidationError: ``days`` is out of range.
            ConfigError: ``scheduler`` is empty or a scheduled command cannot run here.
        """  # ruff: ignore[docstring-extraneous-exception]
        fresh = self.plan(days)
        todo = list(plan) if plan is not None else fresh
        results: list[ScheduledResult] = []
        blocked = False
        for item in todo:
            if blocked and item.command == "/arxiv" and not split_post(item.post)[1]:
                result = ScheduledResult(
                    item, error="skipped: the blacklist could not be saved, the paper would repeat"
                )
            else:
                self._notify(on_start, item)
                result = await self.run_one(item, dry_run=dry_run, thread=thread)
            if item.command == "/arxiv" and result.warning:
                blocked = True
            results.append(result)
            self._notify(on_result, result)
        return SchedulerRun(todo, results)

    @staticmethod
    def _notify(callback: Callable[[Any], None] | None, value: Any) -> None:
        """Call a display callback; whatever it raises must not end a schedule that is already running."""
        if callback is None:
            return
        try:
            callback(value)
        except Exception:  # noqa: BLE001
            logger.exception("scheduler display callback failed")
