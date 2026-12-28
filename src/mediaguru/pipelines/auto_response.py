"""The ``mediaguru auto_response`` cycle and loop: find new comments, answer them one at a time, never twice.

One :func:`run_cycle` recovers what a crash left open, discovers comments (a :class:`~mediaguru.pipelines.auto_sources.
CommentSource` only reads), persists them and then answers the queue oldest first, waiting ``gap`` plus a random
``jitter`` seconds between two replies. :func:`run_forever` repeats it every ``interval`` seconds.

Crash safety, in the order things happen:

1. The eligible comments are queued and the state is saved, THEN the mentions cursor moves: a crash in between only
   re-reads comments the state already knows (it dedupes by id).
2. Before the POST the comment is saved as ``sending``. A ``sending`` comment found at the start of a cycle has an
   unknown outcome: it becomes ``failed`` and is never sent again.
3. Any failure of one comment (LLM, X, a bug) is recorded for that comment only; the others are still answered.
   A transient error BEFORE the POST (a retryable X error, an LLM outage) leaves the comment queued for a later
   cycle, up to :data:`MAX_PREPARE_ATTEMPTS` tries; a failure of the POST itself is never retried.

Bounded retries: the sources never move past a comment they did not read (a truncated mentions poll keeps the cursor,
a timeline post whose search looks incomplete keeps its old reply count), so a fault that repeats would hold the
state forever. After :data:`MAX_TRUNCATED_POLLS` truncated polls the cursor moves anyway and the skipped range is
logged; after :data:`MAX_SEARCH_ATTEMPTS` incomplete searches of a post its new reply count is accepted.

One process per data folder: a real run takes the OS lock :attr:`~mediaguru.pipelines.auto_state.AutoState.lock_path`
for the whole of :func:`run_cycle` / :func:`run_forever` (the CLI takes it earlier, for the whole command, and the
calls then find it held). An SDK caller that opens the state itself should hold
:func:`~mediaguru.pipelines.auto_state.hold_instance_lock` around ``AutoState.open`` too, or the state it read may be
stale by the time the lock is taken. A second process gets :class:`~mediaguru.errors.ConfigError`.

A dry run (``Options.dry``) sends nothing, saves nothing, merges no reply count and never waits; the comments it
shows are remembered in memory only, so one process does not show the same one twice.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from mediaguru import drafting
from mediaguru.errors import ConfigError, MediaGuruError, PlatformError
from mediaguru.models import Post
from mediaguru.pipelines.auto_reply import ReplyRejected, build_thread, compose_reply, printable
from mediaguru.pipelines.auto_sources import Fetched, MentionsSource, TimelineSource, eligible
from mediaguru.pipelines.auto_state import MIN_POST_ID, hold_instance_lock, snowflake_at

if TYPE_CHECKING:
    import httpx

    from mediaguru.client import MediaGuru
    from mediaguru.config import Settings
    from mediaguru.drafting import ChatLike
    from mediaguru.pipelines.auto_sources import CommentSource
    from mediaguru.pipelines.auto_state import AutoState, CursorStore, UserCache
    from mediaguru.platforms.base import Platform
    from mediaguru.platforms.x import XPlatform
    from mediaguru.platforms.x_read import XPost, XUser
    from mediaguru.tokens import Token

logger = logging.getLogger(__name__)

MAX_TRUNCATED_POLLS = 3  # consecutive truncated mentions polls before the cursor moves past the unread range
MAX_SEARCH_ATTEMPTS = 3  # incomplete searches of one timeline post before its new reply count is accepted
SEED_MARGIN = 3600.0  # seconds the first cursor seed lies before the clock: a local clock ahead of X's hides nothing
MAX_PREPARE_ATTEMPTS = 3  # tries (one per cycle) to prepare a reply before a transient error fails the comment


@dataclass(frozen=True, slots=True)
class Outcome:
    """What happened to one comment.

    Attributes:
        comment: The comment that was processed.
        status: ``"replied"``, ``"skipped"``, ``"failed"`` or ``"dry"`` (a reply that would have been sent).
        reply: The reply text (sent, or only shown in a dry run).
        reply_id: Id of our reply when it was posted.
        reason: Why it was skipped or failed.
    """

    comment: XPost
    status: str
    reply: str | None = None
    reply_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Options:
    """How a cycle behaves.

    Attributes:
        source: Where comments are found.
        max_depth: Most replies we send in one conversation; a thread at the limit is skipped.
        gap: Seconds between two replies of one cycle.
        jitter: Up to this many random seconds are added to ``gap``.
        interval: Seconds between two cycles of :func:`run_forever`.
        min_followers: Smallest follower count of an author we answer (0: never read a profile).
        dry: Send nothing, write nothing, do not wait.
    """

    source: CommentSource
    max_depth: int
    gap: float
    jitter: float
    interval: float
    min_followers: int
    dry: bool


class _Skip(Exception):  # noqa: N818
    """A comment that must not be answered; ``reason`` is recorded with the ``skipped`` status."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _LlmFailed(Exception):  # noqa: N818
    """The LLM request failed (transient, nothing was posted); carries the original message."""


def _transient(exc: Exception) -> bool:
    """Whether a failure before the POST is worth another try in a later cycle."""
    return isinstance(exc, _LlmFailed) or (isinstance(exc, MediaGuruError) and getattr(exc, "retryable", False))


def _clean(text: str) -> str:
    """One line of ``text`` without control characters: what may be logged and stored of a text from X or the LLM."""
    return " ".join(printable(text).split())


def _x(platform: Platform) -> XPlatform:
    """The X platform object ``MediaGuru.acall("x", ...)`` hands to an operation."""
    return cast("XPlatform", platform)


def _save(state: AutoState, options: Options) -> None:
    """Persist the state, except in a dry run (whatever the state object was built to do)."""
    if not options.dry:
        state.save()


async def _whoami(mg: MediaGuru) -> dict[str, str]:
    """Our account (``id``, ``name``, ``username``) as X reports it."""

    async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> dict[str, str]:
        return await _x(p).whoami(http, token)

    return await mg.acall("x", op)


async def _resolve_me(mg: MediaGuru, state: AutoState, options: Options) -> tuple[str, str]:
    """Our account id and username: from the state, or from X once (then saved)."""
    me = state.me
    if me is None:
        who = await _whoami(mg)
        if not who.get("id") or not who.get("username"):
            raise PlatformError("X did not return the id and username of the account")  # noqa: EM101, TRY003
        state.set_me(who["id"], who["username"])
        _save(state, options)
        me = {"id": who["id"], "username": who["username"]}
    return me["id"], me["username"]


@dataclass(frozen=True, slots=True)
class _Cycle:
    """Everything one cycle works with, once our own account is known."""

    mg: MediaGuru
    state: AutoState
    cursor: CursorStore
    users: UserCache
    options: Options
    chat_factory: Callable[[Settings], ChatLike] | None
    me_id: str
    username: str
    now: Callable[[], float] = time.time
    deferred: set[str] = field(default_factory=set)

    def save(self) -> None:
        """Persist the state (not in a dry run)."""
        _save(self.state, self.options)

    async def discover(self) -> None:
        """Poll the source; queue what may be answered, persist it, and only then move the cursor."""
        state, options = self.state, self.options
        since = self.cursor.get()
        started = self.now()  # before the poll: a mention made after it is newer than a cursor seeded from this time
        fetched = await options.source.fetch(self.mg, state, self.cursor, me_id=self.me_id)
        keep: list[XPost] = []
        for post in fetched.posts:
            reason = eligible(post, me_id=self.me_id, my_username=self.username)
            if reason is None:
                keep.append(post)
            else:
                logger.info("not answering comment %s: %s", post.id, reason)
        state.enqueue(keep)
        target = self._cursor_target(fetched, since, started)
        if not options.dry:
            self._merge_counts(fetched)
        self.save()
        if target is not None and not options.dry:
            self.cursor.advance(target)

    def _cursor_target(self, fetched: Fetched, since: str | None, started: float) -> str | None:
        """Where the mentions cursor must move after this poll, or ``None`` to leave it (counts truncated polls).

        An account without any mention starts from a synthetic snowflake id for ``started`` (X refuses a
        ``since_id`` that is not a post id), so the first mention that arrives is newer.
        """
        state = self.state
        if fetched.truncated:
            state.truncated_polls += 1
            newest = max((p.id for p in fetched.posts), key=int, default=None)
            if state.truncated_polls < MAX_TRUNCATED_POLLS or newest is None:
                return None
            logger.warning(
                "mentions: %d truncated polls in a row; moving the cursor past the unread range %s..%s",
                state.truncated_polls,
                since,
                newest,
            )
            state.truncated_polls = 0
            return newest
        state.truncated_polls = 0
        empty_bootstrap = since is None and not fetched.posts and fetched.newest_id is None
        if empty_bootstrap and isinstance(self.options.source, MentionsSource):
            # an hour back: a local clock ahead of X's must not hide the first mentions (lossless: this poll found none)
            return str(max(int(snowflake_at(started - SEED_MARGIN)), MIN_POST_ID))
        return fetched.newest_id

    def _merge_counts(self, fetched: Fetched) -> None:
        """Merge the timeline reply counts; a post with an incomplete search keeps its old count a few polls."""
        state = self.state
        if isinstance(self.options.source, TimelineSource):
            state.timeline_started = True
        incomplete = set(fetched.incomplete)
        attempts: dict[str, int] = {}
        for post_id, count in fetched.reply_counts.items():
            if post_id in incomplete:
                attempt = state.search_attempts.get(post_id, 0) + 1
                if attempt < MAX_SEARCH_ATTEMPTS:
                    attempts[post_id] = attempt
                    continue
                logger.warning(
                    "timeline: accepting reply count %d of %s after %d incomplete searches", count, post_id, attempt
                )
            state.reply_counts[post_id] = count
        state.search_attempts = attempts

    async def answer(self, comment: XPost) -> Outcome | None:
        """Process one queued comment.

        Returns:
            The outcome, or ``None`` when a transient error deferred the comment to a later cycle. Every other path
            takes the comment out of the queue (or raises for a systemic fault).
        """
        try:
            text = await self._prepare(comment)
        except (_Skip, ReplyRejected) as exc:
            return self._skip(comment, exc.reason)
        except Exception as exc:  # noqa: BLE001  (non-stop batch: one comment never stops the others)
            if _transient(exc):
                return self._defer(comment, exc)
            return self._fail(comment, exc)
        if self.options.dry:
            self.state.mark(comment.id, "skipped", reason="dry run")  # in memory: not shown again by this process
            return Outcome(comment, "dry", reply=text)
        return await self._send(comment, text)

    async def _prepare(self, comment: XPost) -> str:
        """The reply text for ``comment``; raises :class:`_Skip` or ``ReplyRejected`` when it must not be answered."""
        thread = await build_thread(self.mg, self.state, comment)
        root = thread[0]
        if root.id != comment.conversation_id or root.author_id != self.me_id:
            raise _Skip("not our thread")
        if self.state.replies_in(comment.conversation_id) >= self.options.max_depth:
            raise _Skip("depth limit")
        if self.options.min_followers > 0 and not await self._has_followers(comment.author_id):
            raise _Skip("followers")
        try:
            return await compose_reply(self.mg.settings, thread, me_id=self.me_id, chat_factory=self.chat_factory)
        except ConfigError as exc:  # the LLM could not answer: nothing was posted, so a later cycle may try again
            raise _LlmFailed(str(exc)) from exc

    async def _has_followers(self, author_id: str) -> bool:
        """Whether the author has ``min_followers`` followers (the profile is read once, then cached)."""
        user = self.users.get(author_id)
        if user is None:
            user = await self._profile(author_id)
            if not self.options.dry:
                self.users.put(user)
        return user.followers is not None and user.followers >= self.options.min_followers

    async def _profile(self, author_id: str) -> XUser:
        """Read one author profile."""

        async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> XUser:
            return await _x(p).user_by_id(http, token, author_id)

        return await self.mg.acall("x", op)

    async def _send(self, comment: XPost, text: str) -> Outcome | None:
        """Post the reply. The ``sending`` marker is on disk first: a crash after the POST never sends it twice.

        Returns:
            The outcome, or ``None`` when the marker could not be saved: nothing was posted and the comment stays
            queued for a later cycle.
        """
        attempts = self.state.prepare_attempts.get(comment.id, 0)
        self.state.mark(comment.id, "sending", conversation_id=comment.conversation_id)
        try:
            self.save()
        except Exception as exc:  # noqa: BLE001  (without a durable marker nothing may be posted)
            self.state.requeue(comment, attempts=attempts)
            self.deferred.add(comment.id)
            logger.warning("comment %s deferred: the state could not be saved before posting: %s", comment.id, exc)
            return None
        try:
            report = await self.mg.apost(Post(text, reply_to=comment.id), to=["x"])
        except Exception as exc:  # noqa: BLE001  (a reply that raised may or may not be public: never retried)
            return self._fail(comment, exc, reply=text)
        result = report["x"]
        if not result.ok:
            return self._fail(comment, result.error or "X refused the reply", reply=text)
        self.state.mark(comment.id, "replied", reply_id=result.id)
        self.state.bump_thread(comment.conversation_id)
        self.save()
        logger.info("replied to %s with %s", comment.id, result.id)
        return Outcome(comment, "replied", reply=text, reply_id=result.id)

    def _defer(self, comment: XPost, error: Exception) -> Outcome | None:
        """Keep ``comment`` queued for a later cycle after a transient error; the third failure marks it failed."""
        attempts = self.state.bump_attempt(comment.id)
        if attempts >= MAX_PREPARE_ATTEMPTS:
            return self._fail(comment, str(error))
        self.deferred.add(comment.id)
        self.save()
        logger.warning(
            "comment %s deferred (attempt %d of %d): %s", comment.id, attempts, MAX_PREPARE_ATTEMPTS, _clean(str(error))
        )
        return None

    def _skip(self, comment: XPost, reason: str) -> Outcome:
        """Record ``comment`` as skipped."""
        self.state.mark(comment.id, "skipped", reason=reason)
        self.save()
        logger.info("skipped comment %s: %s", comment.id, reason)
        return Outcome(comment, "skipped", reason=reason)

    def _fail(self, comment: XPost, error: Exception | str, *, reply: str | None = None) -> Outcome:
        """Record ``comment`` as failed (``error`` is an exception or a message already free of secrets).

        The reason is one line without control characters, wherever it is logged, stored or shown.
        """
        if isinstance(error, MediaGuruError | str):
            reason = _clean(str(error))  # X error bodies and LLM errors are untrusted text
            logger.warning("comment %s failed: %s", comment.id, reason)
        else:
            reason = f"unexpected {type(error).__name__}"
            logger.error("comment %s failed unexpectedly", comment.id, exc_info=error)
        self.state.mark(comment.id, "failed", reason=reason)
        self.save()
        return Outcome(comment, "failed", reply=reply, reason=reason)


def _notify(on_outcome: Callable[[Outcome], None] | None, outcome: Outcome) -> None:
    """Hand ``outcome`` to the callback; a callback that raises is logged, never fatal."""
    if on_outcome is None:
        return
    try:
        on_outcome(outcome)
    except Exception:  # noqa: BLE001
        logger.exception("on_outcome callback failed")


def _guard(state: AutoState, options: Options) -> AbstractContextManager[None]:
    """What a run must hold: nothing for a dry run, else the instance lock (and a state that persists).

    Raises:
        ConfigError: A real run with a state that does not persist: a reply would go out with no durable marker.
    """
    if options.dry:
        return nullcontext()
    if not state.persistent:
        raise ConfigError("a real run needs a state that persists (open it with persist=True); use dry for a preview")  # noqa: EM101, TRY003
    return hold_instance_lock(state.lock_path)


async def preflight(
    mg: MediaGuru,
    state: AutoState,
    options: Options,
    *,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
) -> None:
    """Check once, before the loop, what would otherwise fail every comment: the LLM and the X authorization.

    Builds a chat (and drops it: a chat keeps its history, so every reply gets a new one), asks the client for a
    valid X token (no request unless it must be refreshed) and learns our account (one request, only when the state
    does not know it yet; saved unless ``options.dry``).

    Args:
        mg: The client.
        state: Queue and outcomes; its ``me`` is filled in.
        options: Only ``dry`` is read.
        chat_factory: Builds the chat (default :func:`mediaguru.drafting.default_chat`).

    Raises:
        ConfigError: The LLM cannot be set up (``mediaguru[llm]`` missing, no usable provider).
        AuthError: X is not authorized or the token cannot be refreshed.
    """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
    (chat_factory or drafting.default_chat)(mg.settings)

    async def op(_p: Platform, _http: httpx.AsyncClient, _token: Token) -> None:  # ruff: ignore[unused-async]
        return None

    await mg.acall("x", op)
    await _resolve_me(mg, state, options)


async def run_cycle(  # noqa: PLR0913
    mg: MediaGuru,
    state: AutoState,
    cursor: CursorStore,
    users: UserCache,
    options: Options,
    *,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
    on_outcome: Callable[[Outcome], None] | None = None,
    now: Callable[[], float] = time.time,
) -> list[Outcome]:
    """Discover new comments and answer the queue, oldest first.

    A real run holds the instance lock for the cycle (unless the caller already holds it).

    Args:
        mg: The client.
        state: Queue and outcomes (opened with ``persist=False`` for a dry run).
        cursor: The mentions cursor.
        users: The author cache (used only when ``options.min_followers`` is above 0).
        options: Source and limits.
        chat_factory: Builds the chat for the LLM (default :func:`mediaguru.drafting.default_chat`).
        sleep: Awaitable sleep between two replies; replaced in tests.
        rng: Random source of the jitter.
        on_outcome: Called with each outcome as soon as it exists.
        now: Clock in seconds (seeds the cursor of an account without mentions); replaced in tests.

    Returns:
        One outcome per comment processed, in the order they were processed.

    Raises:
        ConfigError: Another ``auto_response`` runs on this data folder, or a real run has a state that does not
            persist.
    """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
    with _guard(state, options):
        return await _cycle(mg, state, cursor, users, options, chat_factory, sleep, rng, on_outcome, now)


async def _cycle(  # noqa: PLR0913
    mg: MediaGuru,
    state: AutoState,
    cursor: CursorStore,
    users: UserCache,
    options: Options,
    chat_factory: Callable[[Settings], ChatLike] | None,
    sleep: Callable[[float], Awaitable[None]],
    rng: random.Random | None,
    on_outcome: Callable[[Outcome], None] | None,
    now: Callable[[], float],
) -> list[Outcome]:
    """The body of :func:`run_cycle`, with the lock already held."""
    rng = rng or random.Random()  # noqa: S311  (jitter, not security related)
    recovered = state.recover_unknown()
    if recovered:
        logger.warning("comments %s were being sent when the last run stopped: not sent again", ", ".join(recovered))  # noqa: E501
        _save(state, options)
    me_id, username = await _resolve_me(mg, state, options)
    cycle = _Cycle(mg, state, cursor, users, options, chat_factory, me_id, username, now)
    await cycle.discover()
    outcomes: list[Outcome] = []
    while (comment := state.next_pending(cycle.deferred)) is not None:
        outcome = await cycle.answer(comment)
        if outcome is None:  # deferred: no gap, the next comment goes on
            continue
        outcomes.append(outcome)
        _notify(on_outcome, outcome)
        if outcome.status != "skipped" and not options.dry and state.next_pending(cycle.deferred) is not None:  # noqa: E501
            await sleep(options.gap + rng.uniform(0, options.jitter))
    logger.info(
        "auto_response cycle: %d replied, %d skipped, %d failed, %d dry",
        *(sum(o.status == s for o in outcomes) for s in ("replied", "skipped", "failed", "dry")),
    )
    return outcomes


async def run_forever(  # noqa: PLR0913
    mg: MediaGuru,
    state: AutoState,
    cursor: CursorStore,
    users: UserCache,
    options: Options,
    *,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: random.Random | None = None,
    on_outcome: Callable[[Outcome], None] | None = None,
    rounds: int | None = None,
    on_round: Callable[[list[Outcome]], None] | None = None,
) -> None:
    """Run :func:`run_cycle` every ``options.interval`` seconds until cancelled (or ``rounds`` passes, for tests).

    A round that raises (X down, no token) is logged and the next round runs. A real run holds the instance lock
    for the whole loop, the pauses between rounds included.

    Args:
        mg: The client.
        state: Queue and outcomes.
        cursor: The mentions cursor.
        users: The author cache.
        options: Source and limits.
        chat_factory: Builds the chat for the LLM.
        sleep: Awaitable sleep (between replies and between rounds); replaced in tests.
        rng: Random source of the jitter.
        on_outcome: Called with each outcome as soon as it exists.
        rounds: Stop after this many rounds; ``None`` means never.
        on_round: Called with the outcomes of each round.

    Raises:
        ConfigError: Another ``auto_response`` runs on this data folder, or a real run
            has a state that does not persist (checked once, before the first round).
    """  # ruff: ignore[docstring-extraneous-exception]
    with _guard(state, options):
        await _loop(mg, state, cursor, users, options, chat_factory, sleep, rng, on_outcome, rounds, on_round)


async def _loop(  # noqa: PLR0913
    mg: MediaGuru,
    state: AutoState,
    cursor: CursorStore,
    users: UserCache,
    options: Options,
    chat_factory: Callable[[Settings], ChatLike] | None,
    sleep: Callable[[float], Awaitable[None]],
    rng: random.Random | None,
    on_outcome: Callable[[Outcome], None] | None,
    rounds: int | None,
    on_round: Callable[[list[Outcome]], None] | None,
) -> None:
    """The body of :func:`run_forever`, with the lock already held."""
    done = 0
    while rounds is None or done < rounds:
        try:
            outcomes = await run_cycle(
                mg,
                state,
                cursor,
                users,
                options,
                chat_factory=chat_factory,
                sleep=sleep,
                rng=rng,
                on_outcome=on_outcome,
            )
        except Exception:  # noqa: BLE001
            logger.exception("auto_response cycle failed; trying again next round")
            outcomes = []
        done += 1
        if on_round is not None:
            try:
                on_round(outcomes)
            except Exception:  # noqa: BLE001
                logger.exception("on_round callback failed")
        if rounds is None or done < rounds:
            await sleep(options.interval)
