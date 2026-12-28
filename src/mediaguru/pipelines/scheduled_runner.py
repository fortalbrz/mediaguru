"""Publishes the saved scheduled posts whose time has come, one per round.

``run_due`` is one pass over the store; ``run_forever`` repeats it every ``CHECK_SECONDS``. When several posts are due
only the oldest is published, and the others move to the next hours of the ``scheduler`` setting. A post is claimed
before it is published, so two runners never publish the same post. Only a draft whose publication was confirmed is
removed: a post that reached one platform and failed on the other goes back to the pending posts with just the failed
drafts, and is retried every round until it is confirmed everywhere. A post whose outcome is unknown (a crash mid-send,
Ctrl+C or a cancellation) while publishing is recorded in ``done/`` as failed and not retried, because it may already be
public; one while over-limit drafts are being shortened (nothing sent yet) puts the post back to pending untouched.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING

from mediaguru.drafting import Draft
from mediaguru.errors import MediaGuruError
from mediaguru.fitting import fit_drafts
from mediaguru.pipelines.publishing import PostImage, publish_drafts

if TYPE_CHECKING:
    from mediaguru.client import MediaGuru
    from mediaguru.models import PostResult
    from mediaguru.scheduled_posts import SavedPost, ScheduledStore

logger = logging.getLogger(__name__)

CHECK_SECONDS = 600.0
MAYBE_POSTED = "some platforms may already have been posted: check the accounts"
INTERRUPTED = "interrupted; may or may not have been posted"


@dataclass(frozen=True, slots=True)
class DueResult:
    """The outcome of publishing one saved post.

    Attributes:
        post: The post that was published.
        results: One result per draft and platform.
        error: Why nothing (or not everything) was published, when something raised.
        warning: A problem that did not stop the post, such as a missing image.
        remaining: Drafts not confirmed as published; they stay saved and are retried next round.
    """

    post: SavedPost
    results: list[PostResult]
    error: str | None
    warning: str | None
    remaining: tuple[Draft, ...] = ()

    @property
    def ok(self) -> bool:
        """True when nothing raised, at least one result exists and every result is ok."""
        return self.error is None and bool(self.results) and all(r.ok for r in self.results)

    @property
    def went_out(self) -> bool:
        """True when something of the post is public, or may be (a crash mid-send leaves nothing to retry)."""
        return not self.remaining or any(r.ok for r in self.results)


async def _publish(
    mg: MediaGuru, post: SavedPost, fitted: tuple[Draft, ...]
) -> tuple[list[PostResult], tuple[Draft, ...], str | None, str | None]:
    """Publish the ``fitted`` drafts of a claimed post; never raises. Returns ``(results, remaining, error, warning)``.

    ``remaining`` are the drafts to retry: those with no confirmed publication. A draft with any ok result counts as
    published (a thread that stopped half way is not sent again: that would repeat its first tweets). When the
    pre-flight validation fails nothing was sent, so every draft remains. After a crash the outcome is unknown: nothing
    remains, because a retry could post twice.

    ``fitted`` are the drafts of the post with the over-limit ones already shortened (``_fit``, run by ``run_due``
    before this, while nothing is sent): they are what is published and, when they remain, what is saved again, so a
    failed pre-flight or send does not throw the fitted text away and the next round does not ask the LLM again.
    """
    image: PostImage | None = None
    warning: str | None = None
    if post.image is not None:
        if post.image.is_file():
            image = PostImage(post.image, post.alt or "")
        else:
            warning = f"image {post.image.name} is missing; posted without it"
            logger.warning("scheduled post %s: %s", post.id, warning)
    try:
        sent = await publish_drafts(mg, fitted, image=image)
    except MediaGuruError as exc:
        return [], fitted, str(exc), warning
    except Exception as exc:  # noqa: BLE001
        logger.exception("scheduled post %s crashed", post.id)
        return [], (), f"{type(exc).__name__}: {exc} ({MAYBE_POSTED})", warning
    remaining = tuple(d for d, results in sent if not any(r.ok for r in results))
    return [r for _, results in sent for r in results], remaining, None, warning


async def _fit(mg: MediaGuru, store: ScheduledStore, post: SavedPost) -> tuple[Draft, ...]:
    """Shorten the over-limit drafts of a claimed post (``fit_drafts``, which never raises but for an interruption).

    Nothing has been sent yet, so an interruption (``KeyboardInterrupt``, ``asyncio.CancelledError``) puts the post
    back to pending with its original drafts, as if it had never been claimed, and propagates.
    """
    try:
        return (await fit_drafts(mg.settings, post.drafts)).drafts
    except BaseException:  # Ctrl+C, cancellation: nothing was sent, so the post goes back untouched
        try:
            store.release(post, post.drafts, [])
        except (OSError, MediaGuruError):
            logger.exception("cannot put scheduled post %s back after an interrupted fit", post.id)
        raise


def _first_error(results: list[PostResult]) -> str | None:
    """The first failure message of a round, for the saved post's ``last_error``."""
    return next((f"{r.platform}: {r.error or 'failed'}" for r in results if not r.ok), None)


async def _publish_claimed(mg: MediaGuru, store: ScheduledStore, post: SavedPost) -> DueResult:
    """Fit, publish and record one claimed post (see ``run_due`` for what an interruption leaves behind)."""
    fitted = await _fit(mg, store, post)
    if fitted != post.drafts:
        logger.warning(
            "scheduled post %s: over-limit text shortened before publishing (%s)",
            post.id,
            ", ".join(f"{o.platform}/{o.language}" for o, n in zip(post.drafts, fitted, strict=True) if o != n),
        )
    try:
        results, remaining, error, warning = await _publish(mg, post, fitted)
    except BaseException:  # Ctrl+C, cancellation: record it (never re-published), then let it stop us
        try:
            store.finish(post, ok=False, results=[], error=INTERRUPTED, drafts=fitted)
        except (OSError, MediaGuruError):
            logger.exception("cannot record that scheduled post %s was interrupted", post.id)
        raise
    result = DueResult(post, results, error, warning, remaining)
    dicts = [r.to_dict() for r in results]
    try:
        if remaining:
            store.release(post, remaining, dicts, error or _first_error(results))
        else:
            store.finish(post, ok=result.ok, results=dicts, error=error, warning=warning, drafts=fitted)
    except (OSError, MediaGuruError):
        logger.exception("cannot record the outcome of scheduled post %s", post.id)
    return result


def _slots(hours: Iterable[time], after: datetime) -> Iterator[datetime]:
    """Every ``hours`` of every day later than ``after``, in order, without end (``hours`` must not be empty)."""
    ordered = sorted(set(hours))
    for offset in itertools.count():
        for hour in ordered:
            if (when := datetime.combine(after.date() + timedelta(days=offset), hour)) > after:
                yield when


def _postponed(
    overdue: Sequence[SavedPost], waiting: Sequence[SavedPost], slots: Iterator[datetime]
) -> list[tuple[SavedPost, datetime]]:
    """The new time of every post to move: the ``overdue`` ones take the next ``slots``, in order.

    A waiting post saved for exactly a slot that is taken moves to the next one, and so on until a slot is free; a post
    saved for any other time stays where it is.
    """
    moves: list[tuple[SavedPost, datetime]] = []
    queue = deque(overdue)
    while queue:
        when = next(slots)
        queue.extend(p for p in waiting if p.when == when)
        moves.append((queue.popleft(), when))
    return moves


def _postpone(mg: MediaGuru, store: ScheduledStore, tried: set[str], now: datetime) -> None:
    """Move the due posts this round did not try to the next hours of the ``scheduler`` setting; never raises for one.

    Without ``scheduler`` hours there is nowhere to move them: they stay due, and each round publishes one.
    """
    pending = [p for p in store.pending() if p.id not in tried]
    overdue = [p for p in pending if p.when <= now]
    if not overdue:
        return
    hours = [entry.hour for entry in mg.settings.scheduler]
    if not hours:
        logger.warning(
            "%d more due posts wait (no scheduler hours to move them to): one goes out per round", len(overdue)
        )
        return
    for post, when in _postponed(overdue, [p for p in pending if p.when > now], _slots(hours, now)):
        try:
            moved = store.reschedule(post, when)
        except (OSError, MediaGuruError):
            logger.exception("cannot postpone scheduled post %s", post.id)
            continue
        if moved:
            logger.warning(
                "scheduled post %s (%s) postponed from %s to %s",
                post.id,
                post.subject,
                f"{post.when:%Y-%m-%d %H:%M}",
                f"{when:%Y-%m-%d %H:%M}",
            )


async def run_due(
    mg: MediaGuru, store: ScheduledStore, *, now: Callable[[], datetime] = datetime.now
) -> list[DueResult]:
    """Publish the oldest post whose time has come and postpone the other due ones.

    One post goes out per call, so a backlog (the runner was down, the machine asleep) is never published all at once:
    the other due posts move, in order, to the next hours of the ``scheduler`` setting, and a post already waiting for
    one of those hours moves to the following one, until an hour is free. Posts saved for any other time are not moved.
    Without ``scheduler`` hours nothing moves and the next call publishes the next post. When nothing of the oldest
    post was published it stays due, to be retried, and the next due post is tried; when none goes out nothing is
    postponed. A post that may be public (it crashed mid-send, or another runner has just claimed it) ends the call too.

    The outcome, with its error and warning, is recorded in ``done/`` once every draft is published (with the text
    that was sent; when over-limit drafts were shortened, the saved ones are kept there as ``fitted_from``); a post with
    unconfirmed drafts stays pending with only those (see the module docstring). An interruption (``KeyboardInterrupt``,
    ``asyncio.CancelledError``) during a publish records that post as failed with ``INTERRUPTED`` and propagates; one
    while the over-limit drafts are being shortened (nothing sent) puts the post back to pending as it was and
    propagates.

    Args:
        mg: The client.
        store: Where the posts are saved.
        now: Clock returning naive local time.

    Returns:
        One result per post this call tried to publish: the failed ones, then the one that went out, if any.
    """
    out: list[DueResult] = []
    tried: set[str] = set()
    for post in store.due(now()):
        tried.add(post.id)
        try:
            if not store.claim(post):
                break  # another runner is publishing it, and postpones the others
        except (OSError, MediaGuruError):
            logger.exception("cannot claim scheduled post %s; skipping it", post.id)
            continue
        result = await _publish_claimed(mg, store, post)
        out.append(result)
        if result.went_out:
            _postpone(mg, store, tried, now())
            break
    return out


async def run_forever(  # noqa: PLR0913
    mg: MediaGuru,
    store: ScheduledStore,
    *,
    interval: float = CHECK_SECONDS,
    now: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_round: Callable[[list[DueResult]], None] | None = None,
    rounds: int | None = None,
) -> None:
    """Run ``run_due`` every ``interval`` seconds until cancelled (or ``rounds`` passes, for tests).

    Args:
        mg: The client.
        store: Where the posts are saved.
        interval: Seconds between passes.
        now: Clock returning naive local time.
        sleep: Awaitable sleep; replaced in tests.
        on_round: Called with the results of each pass.
        rounds: Stop after this many passes; ``None`` means never.
    """
    done = 0
    while rounds is None or done < rounds:
        try:
            results = await run_due(mg, store, now=now)
        except Exception:  # noqa: BLE001
            logger.exception("scheduled posts check failed; trying again next round")
            results = []
        done += 1
        if on_round is not None:
            try:
                on_round(results)
            except Exception:  # noqa: BLE001
                logger.exception("on_round callback failed")
        if rounds is None or done < rounds:
            await sleep(interval)
