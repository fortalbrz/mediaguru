"""``SchedulerPost``: post on a daily schedule for the next few days.

Started with ``/scheduler DAYS`` in ``mediaguru chat`` or ``mediaguru scheduler DAYS`` (an optional ``--dry-run``,
``--yes`` and ``--thread``). ``scheduler`` in ``config.toml`` lists what to post and at which local
time of day (see :class:`~mediaguru.config.ScheduleEntry`). For ``DAYS`` days, counting today, every entry becomes one
scheduled post; an entry whose time has already passed today is ignored. The service then waits for each time in turn
and runs the chat command (``/write SUBJECT``, ``/arxiv [LINK]``,
:class:`~mediaguru.pipelines.arxiv.ArxivResumePost`; ``/resume LINK``,
:class:`~mediaguru.pipelines.link_resume.LinkResumePost`; ``/common_topic [trend]``,
:class:`~mediaguru.pipelines.common_topic.CommonTopicPost`) **unattended, without asking for confirmation**.
When ``[llm] image`` is on, one image is generated for each post and attached to all of its platform and language
versions (the first tweet of an X thread); if it cannot be made, the post goes out without it. A dry run makes no image.

The schedule lives in the running process: nothing is stored, so stopping it (Ctrl+C, closing the chat) cancels
everything that has not run yet. One failing post is logged and reported, never the end of the schedule. A dry run
(``dry_run=True``) does not wait: every post is validated immediately and nothing is sent.
"""

from __future__ import annotations

import asyncio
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

logger = logging.getLogger(__name__)

MAX_DAYS = 31
GRACE = timedelta(minutes=30)  # a post later than this (suspended machine, long run) is skipped, not posted stale
WAKE_SECONDS = 30.0  # longest single sleep, so a suspended machine or a clock change is noticed

Runner = Callable[[bool, bool], Awaitable[Any]]  # (dry_run, thread) -> a pipeline run with ``results``


@dataclass(frozen=True, slots=True)
class ScheduledPost:
    """One post waiting for its time.

    Attributes:
        when: Local date and time it is due.
        post: The chat command line to run (``/write SUBJECT``, ``/arxiv [LINK]``, ``/resume LINK``,
            ``/common_topic [trend]``).
    """

    when: datetime
    post: str

    @property
    def command(self) -> str:
        """The chat command alone (``/write``, ``/arxiv``, ``/resume`` or ``/common_topic``)."""
        return split_post(self.post)[0]


@dataclass(frozen=True, slots=True)
class WriteRun:
    """What a scheduled ``/write`` produced.

    Attributes:
        drafts: The posts written about the subject.
        results: Per draft, what each platform answered.
    """

    drafts: list[Draft]
    results: list[tuple[Draft, list[PostResult]]]


@dataclass(frozen=True, slots=True)
class ScheduledResult:
    """What became of one scheduled post.

    Attributes:
        item: The scheduled post.
        run: What the pipeline returned (``CommonTopicRun`` or ``ArxivRun``; None when it failed before publishing).
        error: Why it failed before publishing (None otherwise).
    """

    item: ScheduledPost
    run: Any | None = None
    error: str | None = None

    @property
    def warning(self) -> str | None:
        """A problem after publishing (``/arxiv``: the blacklist could not be saved), when the run reported one."""
        return getattr(self.run, "warning", None)

    @property
    def ok(self) -> bool:
        """True when the pipeline ran, every platform accepted its posts and nothing was left half done."""
        results = [r for _, answers in getattr(self.run, "results", []) for r in answers]
        return self.error is None and self.warning is None and bool(results) and all(r.ok for r in results)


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
        """True when every scheduled post went out (an empty plan is fine)."""
        return len(self.results) == len(self.plan) and all(r.ok for r in self.results)


class SchedulerPost:
    """Service: plan the posts of the next days from ``scheduler`` and publish each at its time."""

    def __init__(
        self,
        mg: MediaGuru,
        *,
        schedule: Sequence[ScheduleEntry] | None = None,
        runners: Mapping[str, Runner] | None = None,
        now: Callable[[], datetime] = datetime.now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Bind the service to a client.

        Args:
            mg: The client that publishes (its settings hold the schedule).
            schedule: What to post and when (default: the ``scheduler`` setting; ``mediaguru scheduler --input`` gives a
                file's).
            runners: How to run each ``post``: ``(dry_run, thread) -> run``, keyed by the whole ``post`` line or, when
                that is absent, by its command (``/write``). Default: the real pipelines.
            now: The local clock (tests inject one).
            sleep: Asynchronous sleep (tests inject one that advances the fake clock).
        """
        self.mg = mg
        self.settings = mg.settings
        entries = schedule if schedule is not None else self.settings.scheduler
        self._schedule = tuple(sorted(entries, key=lambda e: e.hour))
        self._runners = runners
        self._now = now
        self._sleep = sleep

    def plan(self, days: int) -> list[ScheduledPost]:
        """The posts due in the next ``days`` days, today included, in time order.

        Args:
            days: How many days to schedule (1 = today only), from 1 to :data:`MAX_DAYS`.

        Returns:
            One post per ``scheduler`` entry and day; today's entries whose time has already passed are left out.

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
        first = now.date()
        return [
            ScheduledPost(when, entry.post)
            for offset in range(days)
            for entry in self._schedule
            if (when := datetime.combine(first + timedelta(days=offset), entry.hour)) > now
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
        """How to run the pipeline of a ``post`` command."""
        command, argument = split_post(post)
        if self._runners is not None:
            return self._runners[post] if post in self._runners else self._runners[command]
        mg = self.mg
        with_image = self.settings.create_image

        async def write(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001
            from mediaguru.drafting import DraftSession, ensure_valid  # noqa: PLC0415
            from mediaguru.pipelines.publishing import publish_drafts, try_make_image  # noqa: PLC0415

            drafts = ensure_valid(await DraftSession(mg.settings).adraft(argument, thread=thread))
            image = await try_make_image(mg.settings, drafts) if with_image and not dry_run else None
            return WriteRun(drafts, await publish_drafts(mg, drafts, dry_run=dry_run, image=image))

        async def common_topic(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001
            from mediaguru.pipelines.common_topic import CommonTopicPost  # noqa: PLC0415

            return await CommonTopicPost(mg).arun(
                dry_run=dry_run, thread=thread, trend=argument == "trend", with_image=with_image
            )

        async def resume(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001
            from mediaguru.pipelines.link_resume import LinkResumePost  # noqa: PLC0415

            return await LinkResumePost(mg).arun(argument, dry_run=dry_run, thread=thread, with_image=with_image)

        async def github(dry_run: bool, thread: bool) -> Any:  # noqa: FBT001
            from mediaguru.pipelines.github import GithubPost, parse_target  # noqa: PLC0415

            trend, target = parse_target(argument)
            return await GithubPost(mg).arun(target, trend=trend, dry_run=dry_run, thread=thread, with_image=with_image)

        async def arxiv(dry_run: bool, thread: bool) -> Any:  # noqa: ARG001, FBT001
            try:
                from mediaguru.pipelines.arxiv import ArxivResumePost  # noqa: PLC0415
            except ImportError as exc:
                raise ConfigError('/arxiv needs: pip install "mediaguru[arxiv]"') from exc  # noqa: TRY003

            return await ArxivResumePost(mg).arun(link=argument or None, dry_run=dry_run, with_image=with_image)

        return {"/write": write, "/common_topic": common_topic, "/resume": resume, "/arxiv": arxiv, "/github": github}[
            command
        ]

    async def _wait_until(self, when: datetime, tick: Callable[[timedelta], None] | None = None) -> None:
        """Sleep until ``when`` (in short steps, so a clock change or a suspended machine is noticed).

        ``tick`` receives the time left before each step (progress display; its errors are logged, not raised).
        """
        while (remaining := (when - self._now()).total_seconds()) > 0:
            self._notify(tick, timedelta(seconds=remaining))
            await self._sleep(min(remaining, WAKE_SECONDS))

    async def run_one(self, item: ScheduledPost, *, dry_run: bool = False, thread: bool = False) -> ScheduledResult:
        """Run the pipeline of one scheduled post now; a failure is returned, never raised.

        Args:
            item: The scheduled post.
            dry_run: Validate against the platforms and send nothing.
            thread: Draft the X post as a thread.

        Returns:
            What happened.
        """
        try:
            return ScheduledResult(item, await self._runner(item.post)(dry_run, thread))
        except MediaGuruError as exc:
            logger.warning("scheduled %s at %s failed: %s", item.post, item.when, exc)
            return ScheduledResult(item, error=str(exc))
        except Exception as exc:  # noqa: BLE001  (an unexpected bug in one post must not end the schedule)
            logger.exception("scheduled %s at %s crashed", item.post, item.when)
            return ScheduledResult(item, error=f"{type(exc).__name__}: {exc}")

    async def arun(
        self,
        days: int,
        *,
        plan: Sequence[ScheduledPost] | None = None,
        dry_run: bool = False,
        thread: bool = False,
        on_wait: Callable[[ScheduledPost], None] | None = None,
        on_result: Callable[[ScheduledResult], None] | None = None,
        on_start: Callable[[ScheduledPost], None] | None = None,
        on_tick: Callable[[ScheduledPost, timedelta], None] | None = None,
    ) -> SchedulerRun:
        """Plan ``days`` days and run each post at its time (immediately, one after the other, when ``dry_run``).

        A post that is more than :data:`GRACE` late when its turn comes (a suspended machine, a long run before it) is
        skipped and reported, never posted stale. After an ``/arxiv`` post whose blacklist could not be saved, the
        remaining ``/arxiv`` posts are skipped: they would pick the same paper again.

        Args:
            days: How many days to schedule, today included.
            plan: The plan to run, when the caller already computed (and showed) it with :meth:`plan`; ``days`` is
                then only validated. Default: plan now.
            dry_run: Do not wait and send nothing: every post is only validated.
            thread: Draft the X posts as threads.
            on_wait: Called before waiting for a post (progress display); an exception in it is logged, not raised.
            on_result: Called after each post (progress display); an exception in it is logged, not raised.
            on_start: Called when a post's time has come, just before its pipeline runs (progress display); an
                exception in it is logged, not raised.
            on_tick: Called every few seconds while waiting for a post, with the time left (progress display).

        Returns:
            The plan and what happened to each post. On cancellation (``asyncio.CancelledError``,
            ``KeyboardInterrupt``) the exception propagates; the posts already done were reported to ``on_result``.

        Raises:
            ValidationError: ``days`` is out of range.
            ConfigError: ``scheduler`` is empty or a scheduled command cannot run here.
        """  # ruff: ignore[docstring-extraneous-exception]
        fresh = self.plan(days)
        todo = list(plan) if plan is not None else fresh
        results: list[ScheduledResult] = []
        blocked: set[str] = set()
        for item in todo:
            self._notify(on_wait, item)
            if not dry_run:
                await self._wait_until(item.when, None if on_tick is None else lambda left, i=item: on_tick(i, left))
            late = self._now() - item.when
            if item.command in blocked and not split_post(item.post)[1]:
                result = ScheduledResult(
                    item, error="skipped: the blacklist could not be saved, the paper would repeat"
                )
            elif not dry_run and late > GRACE:
                result = ScheduledResult(item, error=f"missed: it was due {item.when:%H:%M}, {late} ago; not posted")
            else:
                self._notify(on_start, item)
                result = await self.run_one(item, dry_run=dry_run, thread=thread)
            if item.command == "/arxiv" and result.warning:
                blocked.add("/arxiv")
            results.append(result)
            self._notify(on_result, result)
        return SchedulerRun(todo, results)

    @staticmethod
    def _notify(callback: Callable[[Any], None] | None, value: Any) -> None:
        """Call a display callback; whatever it raises must not end a schedule that is already publishing."""
        if callback is None:
            return
        try:
            callback(value)
        except Exception:  # noqa: BLE001
            logger.exception("scheduler display callback failed")
