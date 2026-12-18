"""Where ``mediaguru auto_response`` finds comments to answer: the mentions feed or the account's own timeline.

A source only DISCOVERS candidates. It returns a :class:`Fetched` and never writes the state or the cursor; the
cycle persists what it decides to keep. Eligibility (:func:`eligible`) is a separate, pure check.

Why two sources: the mentions endpoint is cheap and exact (X only lets us reply to posts that summon us, so
mentions are the comments that matter), while the timeline source also finds comments through the reply counters
of our own posts.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, cast

from mediaguru.errors import ValidationError

if TYPE_CHECKING:
    import httpx

    from mediaguru.client import MediaGuru
    from mediaguru.pipelines.auto_state import AutoState, CursorStore
    from mediaguru.platforms.base import Platform
    from mediaguru.platforms.x import XPlatform
    from mediaguru.platforms.x_read import XPage, XPost
    from mediaguru.tokens import Token

logger = logging.getLogger(__name__)

BOOTSTRAP_SIZE = 5  # posts looked at on a first start (the minimum page size of the mentions endpoint)
PAGE_SIZE = 100  # mentions per page once a cursor exists
SEARCH_PAGE = 100  # posts one conversation search returns at most (a full page may hide more replies)
SOURCES = ("mentions", "timeline")
_HANDLE = re.compile(r"@\w+")


@dataclass(frozen=True, slots=True)
class Fetched:
    """What one poll found.

    Attributes:
        posts: Candidate comments (not yet filtered by :func:`eligible`).
        newest_id: Id of the newest mention seen, for the cursor (mentions source); ``None`` when there was none.
        reply_counts: Current ``reply_count`` of our posts, to merge into the state (timeline source).
        truncated: A mentions poll stopped at ``max_pages`` with more pages pending (``newest_id`` is then ``None``).
        incomplete: Ids of timeline posts whose conversation search returned fewer replies than the counter grew,
            or a full page (replies may be missing); the cycle holds back their ``reply_counts`` entry a few polls.
    """

    posts: tuple[XPost, ...] = ()
    newest_id: str | None = None
    reply_counts: Mapping[str, int] = field(default_factory=dict)
    truncated: bool = False
    incomplete: tuple[str, ...] = ()


def _newest(page: XPage) -> str | None:
    """The newest id of a page: X's ``newest_id``, else the largest post id; ``None`` only for an empty page."""
    if page.newest_id is not None:
        return page.newest_id
    return max((p.id for p in page.posts), key=int, default=None)


class CommentSource(Protocol):
    """Finds candidate comments; reads from X, writes nothing."""

    async def fetch(self, mg: MediaGuru, state: AutoState, cursor: CursorStore, *, me_id: str) -> Fetched:
        """Poll once.

        Args:
            mg: The client (its ``acall`` runs the authenticated read).
            state: Auto-response state, read only.
            cursor: Mentions cursor, read only.
            me_id: Id of our account.

        Returns:
            What was found; the caller persists it.
        """
        ...


def _x(platform: Platform) -> XPlatform:
    """The X platform object ``MediaGuru.acall("x", ...)`` hands to an operation."""
    return cast("XPlatform", platform)


class MentionsSource:
    """Posts that mention us, newer than the stored cursor.

    Without a cursor nothing is answered on a first start: the newest mention only becomes the cursor (a
    bootstrap), unless ``preview`` is set.
    """

    def __init__(self, *, max_pages: int = 20, preview: bool = False) -> None:
        """Create the source.

        Args:
            max_pages: Most pages of 100 mentions read in one poll (20 pages = 2000 pending mentions).
            preview: Dry run on a first start: return the newest mentions instead of only the cursor (a dry run
                never persists a cursor, so it would otherwise always show nothing).
        """
        self._max_pages = max_pages
        self._preview = preview

    async def fetch(self, mg: MediaGuru, state: AutoState, cursor: CursorStore, *, me_id: str) -> Fetched:  # noqa: ARG002
        """Poll the mentions feed once.

        Args:
            mg: The client.
            state: Unused by this source.
            cursor: Supplies ``since_id``.
            me_id: Id of our account.

        Returns:
            Without a cursor: the newest id (``None`` only for an empty page) and no posts (the newest five with
            ``preview``). With a cursor: the
            mentions found and the newest id (``None`` when there were none, or when ``max_pages`` was reached with
            more pages pending, so the cursor never passes a mention that was not read).
        """
        since = cursor.get()

        async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> Fetched:
            px = _x(p)
            if since is None:
                page = await px.mentions(http, token, me_id, max_results=BOOTSTRAP_SIZE)
                return Fetched(posts=page.posts if self._preview else (), newest_id=_newest(page))
            posts: list[XPost] = []
            newest: str | None = None
            token_next: str | None = None
            truncated = True
            for _ in range(self._max_pages):
                page = await px.mentions(
                    http, token, me_id, since_id=since, max_results=PAGE_SIZE, pagination_token=token_next
                )
                posts.extend(page.posts)
                page_newest = _newest(page)
                if page_newest is not None and (newest is None or int(page_newest) > int(newest)):
                    newest = page_newest
                token_next = page.next_token
                if token_next is None:
                    truncated = False
                    break
            if truncated:
                # Newest first: the mentions not read are older than the ones returned, so the cursor must not move.
                logger.warning(
                    "mentions: stopped at %d page(s) with more pending; the cursor was not advanced", self._max_pages
                )
                newest = None
            return Fetched(posts=tuple(posts), newest_id=newest, truncated=truncated)

        fetched = await mg.acall("x", op)
        logger.info("mentions: %d candidate(s), newest id %s", len(fetched.posts), fetched.newest_id)
        return fetched


class TimelineSource:
    """Replies to our own posts, found where a post's ``reply_count`` grew since the last snapshot.

    The first poll only records the counters (a bootstrap), unless ``preview`` is set.
    """

    def __init__(self, posts: int = 50, *, preview: bool = False) -> None:
        """Create the source.

        Args:
            posts: How many of our latest posts to look at.
            preview: Dry run on a first start: search the five newest posts that have replies, as if their
                previous count were 0, instead of only recording the counters.
        """
        self._posts = posts
        self._preview = preview

    async def fetch(self, mg: MediaGuru, state: AutoState, cursor: CursorStore, *, me_id: str) -> Fetched:  # noqa: ARG002
        """Poll our timeline once.

        Args:
            mg: The client.
            state: Supplies the last seen reply counts and whether a snapshot exists.
            cursor: Unused by this source.
            me_id: Id of our account.

        Returns:
            The comments found in the conversations whose counter grew (our own posts included; :func:`eligible`
            drops them) and the current counters of every post read. A searched post is also listed in
            ``incomplete`` when the search returned fewer posts than the growth or a full page (replies may be
            missing): the cycle then keeps its previous counter for a few polls, so the search is repeated.
        """
        started = state.timeline_started
        known = state.reply_counts
        preview_first = self._preview and not started

        async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> Fetched:
            px = _x(p)
            page = await px.user_posts(http, token, me_id, max_results=self._posts)
            counts = {post.id: post.reply_count or 0 for post in page.posts}
            if not started and not preview_first:
                return Fetched(reply_counts=counts)
            newest_first = sorted(page.posts, key=lambda post: int(post.id), reverse=True)
            if preview_first:
                grown = [post for post in newest_first if counts[post.id] > 0][:BOOTSTRAP_SIZE]
            else:
                grown = [post for post in newest_first if counts[post.id] > known.get(post.id, 0)]
            found: dict[str, XPost] = {}
            incomplete: list[str] = []
            for post in grown:
                replies = await px.search_conversation(http, token, post.conversation_id)
                found.update((r.id, r) for r in replies.posts)
                growth = counts[post.id] - known.get(post.id, 0)
                if not (growth <= len(replies.posts) < SEARCH_PAGE):
                    # Search is one page of the last 7 days: replies may be missing; the cycle decides what to do.
                    logger.warning(
                        "timeline: the search for %s found %d post(s) for a reply count growth of %d",
                        post.id,
                        len(replies.posts),
                        growth,
                    )
                    incomplete.append(post.id)
            return Fetched(posts=tuple(found.values()), reply_counts=counts, incomplete=tuple(incomplete))

        fetched = await mg.acall("x", op)
        logger.info("timeline: %d candidate(s), %d post(s) counted", len(fetched.posts), len(fetched.reply_counts))
        return fetched


def eligible(post: XPost, *, me_id: str, my_username: str) -> str | None:
    """Why ``post`` must not be answered, or ``None`` when it may be.

    Args:
        post: A candidate comment.
        me_id: Id of our account.
        my_username: Our username (compared case-insensitively).

    Returns:
        ``"own comment"``, ``"does not mention us"`` (X only allows replies to posts that summon us) or
        ``"empty"`` (nothing left once ``@handles`` and whitespace are removed); ``None`` when eligible.
    """
    if post.author_id == me_id:
        return "own comment"
    if my_username.lower() not in {m.lower() for m in post.mentions}:
        return "does not mention us"
    if not _HANDLE.sub("", post.text).strip():
        return "empty"
    return None


def make_source(name: str, posts: int, *, preview: bool = False) -> CommentSource:
    """Build the source called ``name``.

    Args:
        name: ``"mentions"`` or ``"timeline"``.
        posts: How many of our latest posts the timeline source reads (ignored by ``mentions``).
        preview: Dry-run behaviour on a first start (see the sources).

    Returns:
        The source.

    Raises:
        ValidationError: ``name`` is not a known source.
    """
    if name == "mentions":
        return MentionsSource(preview=preview)
    if name == "timeline":
        return TimelineSource(posts, preview=preview)
    raise ValidationError(f"unknown source {name!r}; choose one of {', '.join(SOURCES)}")  # noqa: EM102, TRY003
