"""Publishes the saved scheduled posts whose time has come.

``run_due`` is one pass over the store; ``run_forever`` repeats it every ``CHECK_SECONDS``. A post is claimed before it
is published and finished afterwards, so a failed post is recorded in ``done/`` and never retried, and two runners
never publish the same post. A publish interrupted by Ctrl+C or a cancellation is still finished (ok false, error
``INTERRUPTED``) before the interruption goes on, so it is never published again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from mediaguru.errors import MediaGuruError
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
    """

    post: SavedPost
    results: list[PostResult]
    error: str | None
    warning: str | None

    @property
    def ok(self) -> bool:
        """True when nothing raised, at least one result exists and every result is ok."""
        return self.error is None and bool(self.results) and all(r.ok for r in self.results)


async def _publish(mg: MediaGuru, post: SavedPost) -> tuple[list[PostResult], str | None, str | None]:
    """Publish one claimed post; never raises. Returns ``(results, error, warning)``."""
    image: PostImage | None = None
    warning: str | None = None
    if post.image is not None:
        if post.image.is_file():
            image = PostImage(post.image, post.alt or "")
        else:
            warning = f"image {post.image.name} is missing; posted without it"
            logger.warning("scheduled post %s: %s", post.id, warning)
    try:
        sent = await publish_drafts(mg, post.drafts, image=image)
    except MediaGuruError as exc:
        return [], str(exc), warning
    except Exception as exc:  # noqa: BLE001
        logger.exception("scheduled post %s crashed", post.id)
        return [], f"{type(exc).__name__}: {exc} ({MAYBE_POSTED})", warning
    return [r for _, results in sent for r in results], None, warning


async def run_due(
    mg: MediaGuru, store: ScheduledStore, *, now: Callable[[], datetime] = datetime.now
) -> list[DueResult]:
    """Publish every pending post whose time has come, oldest first.

    The outcome, with its error and warning, is recorded in ``done/``. An interruption (``KeyboardInterrupt``,
    ``asyncio.CancelledError``) during a publish records that post as failed with ``INTERRUPTED`` and propagates.

    Args:
        mg: The client.
        store: Where the posts are saved.
        now: Clock returning naive local time.

    Returns:
        One result per post this call published (posts claimed by another runner are skipped).
    """
    out: list[DueResult] = []
    for post in store.due(now()):
        try:
            if not store.claim(post):
                continue
        except (OSError, MediaGuruError):
            logger.exception("cannot claim scheduled post %s; skipping it", post.id)
            continue
        try:
            results, error, warning = await _publish(mg, post)
        except BaseException:  # Ctrl+C, cancellation: record it (never re-published), then let it stop us
            try:
                store.finish(post, ok=False, results=[], error=INTERRUPTED)
            except (OSError, MediaGuruError):
                logger.exception("cannot record that scheduled post %s was interrupted", post.id)
            raise
        result = DueResult(post, results, error, warning)
        try:
            store.finish(post, ok=result.ok, results=[r.to_dict() for r in results], error=error, warning=warning)
        except (OSError, MediaGuruError):
            logger.exception("cannot record the outcome of scheduled post %s", post.id)
        out.append(result)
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
