"""Checks the saved scheduled posts against the current prompts and limits, and fixes the ones that do not comply.

``review_all`` reviews the pending posts one after the other; ``review_post`` reviews one. Each post gets its own LLM
chat, narrowed to the post's own platforms and languages (``post_view``), so a review never adds or drops a slot and
never creates an image. Only drafts that are publishable are ever written: a post that still has problems after the
review is reported ``unchanged`` and left as it is. The image, the time and the alt text are never touched.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from mediaguru.drafting import ChatLike, Draft, DraftSession, ReviewOutcome
from mediaguru.errors import MediaGuruError, ValidationError
from mediaguru.fitting import FitResult, fit_drafts

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from mediaguru.config import Settings
    from mediaguru.scheduled_posts import SavedPost, ScheduledStore

logger = logging.getLogger(__name__)

SLOT_ORDER = ("linkedin", "x")
CLAIMED_MEANWHILE = "the post changed or was claimed meanwhile; nothing was written"
FIX_DISCARDED = (
    "the fix was refused (over a limit, links changed or a single X post became a thread); the saved text was kept"  # noqa: E501
)
DUE_NOW = "due now: run_scheduler may still publish the old text if it already loaded this post"


@dataclass(frozen=True, slots=True)
class ReviewResult:
    """The outcome of reviewing one saved post.

    Attributes:
        post: The post as it was read.
        status: ``ok`` (no text to change; a remeasured length or limit alone is not rewritten), ``fixed`` (new
            text, written unless dry), ``unchanged`` (a fix was not possible or not applied; see ``detail``) or
            ``error``.
        drafts: What the post holds after the review (the new drafts when fixed).
        changes: ``platform`` or ``platform/language`` of every draft whose text changed.
        applied: True only when the file was rewritten.
        detail: The error text, why nothing was changed, or (applied fix of a post already due) ``DUE_NOW``.
    """

    post: SavedPost
    status: Literal["ok", "fixed", "unchanged", "error"]
    drafts: tuple[Draft, ...]
    changes: tuple[str, ...]
    applied: bool
    detail: str | None = None


def _label(draft: Draft) -> str:
    """``platform`` or ``platform/language``."""
    return f"{draft.platform}/{draft.language}" if draft.language else draft.platform


def post_view(settings: Settings, drafts: Sequence[Draft]) -> Settings:
    """``settings`` narrowed to the platforms and languages the saved ``drafts`` hold, with no image.

    Args:
        settings: The current settings.
        drafts: The saved drafts of one post.

    Returns:
        A copy whose platforms (LinkedIn, X order) and languages (first-seen order) are exactly the post's.
    """
    present = {d.platform for d in drafts}
    platforms = tuple(p for p in SLOT_ORDER if p in present)
    languages = tuple(dict.fromkeys(d.language for d in drafts if d.language))
    return dataclasses.replace(settings, platforms=platforms, languages=languages, create_image=False)


def _judge(post: SavedPost, outcome: ReviewOutcome, fit: FitResult) -> ReviewResult:
    """Classify a review; ``fixed`` here is not applied yet. Any draft with problems means ``unchanged``.

    A discarded proposal keeps the saved text, except for the drafts the fit step shortened (``fit.fitted``): those
    are still a fix, written as the fit made them. The other drafts stay as saved (not the re-measured copies, which
    could move a link of a text that already fits).
    """
    reviewed = tuple(outcome.drafts)
    problems = "; ".join(f"{_label(d)}: {p}" for d in reviewed for p in d.problems)
    if problems:
        return ReviewResult(post, "unchanged", post.drafts, (), False, f"still has problems: {problems}")
    if outcome.verdict == "discarded":
        shortened = set(fit.fitted)
        reviewed = tuple(
            new if _label(old) in shortened else old for old, new in zip(post.drafts, fit.drafts, strict=True)
        )
        if not shortened:  # a refused proposal and nothing shortened: the saved post stays as it is
            return ReviewResult(post, "unchanged", post.drafts, (), False, FIX_DISCARDED)
    changes = tuple(_label(new) for old, new in zip(post.drafts, reviewed, strict=True) if old.text != new.text)
    if not changes:  # only length/limit/parts were remeasured: nothing worth a rewrite
        return ReviewResult(post, "ok", post.drafts, (), False)
    return ReviewResult(post, "fixed", reviewed, changes, False)


async def review_post(
    settings: Settings,
    store: ScheduledStore,
    post: SavedPost,
    *,
    dry: bool = False,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
) -> ReviewResult:
    """Review one saved post and, unless ``dry``, write the fix.

    Never raises (``KeyboardInterrupt`` and cancellation propagate): any failure is an ``error`` result. A saved draft
    over its limit is first shortened with the LLM (the shortened text counts as a fix); the review then starts from
    those drafts. Only drafts without problems are applied; a post that still has problems (a draft that could not be
    shortened included) is ``unchanged`` and nothing is written.

    Args:
        settings: The current settings.
        store: Where the post is saved.
        post: The pending post.
        dry: Only report what would change.
        chat_factory: Builds the chat (default: the configured LLM; tests inject a fake).

    Returns:
        The outcome; ``applied`` is True only when the file was rewritten.
    """
    try:
        view = post_view(settings, post.drafts)
        fit = await fit_drafts(view, post.drafts, chat_factory=chat_factory)  # a saved over-limit text first
        result = _judge(post, await DraftSession(view, chat_factory).areview(fit.drafts), fit)
        return _apply(store, result) if result.status == "fixed" and not dry else result
    except (MediaGuruError, OSError) as exc:
        logger.warning("review of scheduled post %s failed: %s", post.id, exc)
        return ReviewResult(post, "error", post.drafts, (), False, str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("review of scheduled post %s crashed", post.id)
        return ReviewResult(post, "error", post.drafts, (), False, f"{type(exc).__name__}: {exc}")


def _apply(store: ScheduledStore, fixed: ReviewResult) -> ReviewResult:
    """Write a ``fixed`` result; ``unchanged`` when the post was claimed or changed meanwhile. Raises like the store.

    A post that is already due gets the ``DUE_NOW`` detail: a ``run_scheduler`` round that loaded it before the
    rewrite publishes the text it loaded.
    """
    if not store.replace_drafts(fixed.post, fixed.drafts):
        return ReviewResult(fixed.post, "unchanged", fixed.post.drafts, (), False, CLAIMED_MEANWHILE)
    due = fixed.post.when <= datetime.now()  # noqa: DTZ005 - saved times are naive local times
    return dataclasses.replace(fixed, applied=True, detail=DUE_NOW if due else None)


async def review_all(
    settings: Settings,
    store: ScheduledStore,
    ids: Sequence[str] = (),
    *,
    dry: bool = False,
    chat_factory: Callable[[Settings], ChatLike] | None = None,
    on_start: Callable[[int, int, SavedPost], None] | None = None,
    on_result: Callable[[ReviewResult], None] | None = None,
) -> list[ReviewResult]:
    """Review the pending posts (or just ``ids``), one after the other, oldest first.

    Args:
        settings: The current settings.
        store: Where the posts are saved.
        ids: Post ids to review; none means every pending post.
        dry: Only report what would change.
        chat_factory: Builds one chat per post (default: the configured LLM; tests inject a fake).
        on_start: Called with ``(index, total, post)`` (1-based) right before each post is reviewed, before any LLM
            call; ``total`` is the number of posts that will be reviewed (the CLI shows the progress with it).
        on_result: Called with each result as soon as its post is done (the CLI counts them on Ctrl+C).

    Returns:
        One result per reviewed post, in ``pending()`` order.

    Raises:
        ValidationError: An id is not a pending post (raised before any LLM call).
    """
    pending = store.pending()
    if ids:
        known = {p.id for p in pending}
        for post_id in ids:
            if post_id not in known:
                raise ValidationError(f"no scheduled post with id {post_id}")  # noqa: TRY003
        wanted = set(ids)
        pending = [p for p in pending if p.id in wanted]
    results: list[ReviewResult] = []
    for index, post in enumerate(pending, start=1):
        if on_start is not None:
            on_start(index, len(pending), post)
        results.append(await review_post(settings, store, post, dry=dry, chat_factory=chat_factory))
        if on_result is not None:
            on_result(results[-1])
    return results
