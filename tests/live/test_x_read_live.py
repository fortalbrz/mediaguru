"""Live test of the X read endpoints behind ``mediaguru auto_response`` (reads only, posts nothing).

Prerequisites: ``X_CLIENT_ID``, ``X_CLIENT_SECRET`` and an authorized token (``mediaguru auth x``); without them the
test skips. Cost: three owned reads of at most five posts each (about $0.001 per post returned, see
``docs/api-reference.md``). It reads the real account: run it on purpose with
``uv run pytest -m live --no-cov -s tests/live/test_x_read_live.py``.

It settles the UNVERIFIED items of ``docs/api-reference.md``: the ``tweet.fields`` parameter name, the
``public_metrics.reply_count`` field, whether a mention keeps its leading ``@`` and the shape of an empty page.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest

from mediaguru.platforms.x_read import XPage, XPost

if TYPE_CHECKING:
    import httpx

    from mediaguru import MediaGuru
    from mediaguru.platforms.base import Platform
    from mediaguru.platforms.x import XPlatform
    from mediaguru.tokens import Token

pytestmark = pytest.mark.live


def _reads(mg: MediaGuru) -> tuple[XPage, XPage]:
    """``whoami``, then the first page of the mentions and of the timeline of the authorized account."""

    async def op(p: Platform, http: httpx.AsyncClient, token: Token) -> tuple[XPage, XPage]:
        x = cast("XPlatform", p)
        me = await x.whoami(http, token)
        assert me["id"], "whoami returned no id"
        mentions = await x.mentions(http, token, me["id"], max_results=5)
        timeline = await x.user_posts(http, token, me["id"], max_results=5)
        return mentions, timeline

    return asyncio.run(mg.acall("x", op))


def test_read_endpoints_parse(x_mg: MediaGuru) -> None:
    """Mentions and timeline pages parse into ``XPost`` objects (or are empty) and print what the docs leave open."""
    mentions, timeline = _reads(x_mg)
    for page in (mentions, timeline):
        assert isinstance(page, XPage)
        assert all(isinstance(post, XPost) for post in page.posts)
    for post in timeline.posts:
        assert post.id
        assert post.reply_count is None or isinstance(post.reply_count, int)
    # What the UNVERIFIED items of docs/api-reference.md need (visible with ``-s``; ids and counts only, no text).
    print(  # noqa: T201
        f"mentions={len(mentions.posts)} timeline={len(timeline.posts)}"
        f" newest_id(mentions)={mentions.newest_id} newest_id(timeline)={timeline.newest_id}"
        f" timeline-reply_counts={[p.reply_count for p in timeline.posts]}"
        f" mention-text-starts-with-@={[p.text.startswith('@') for p in mentions.posts]}"
    )
