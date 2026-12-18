"""Read side of the X v2 API: plain dataclasses and pure parsers (no network, no state).

``XPlatform`` (``platforms/x.py``) sends the requests; everything about the shape of a response lives here, so a
live test can adjust one place. Field and parameter names the docs leave open (``FIELDS_PARAM``, the
``reply_count`` metric, the shape of an empty result) are UNVERIFIED and isolated below.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Self

from mediaguru.errors import PlatformError

# UNVERIFIED: the docs say ``post.fields`` in places; the v2 endpoints accept ``tweet.fields``.
FIELDS_PARAM = "tweet.fields"
POST_FIELDS = "author_id,conversation_id,created_at,entities,lang,public_metrics,referenced_tweets"
USER_FIELDS = "public_metrics"
MAX_IDS = 100  # ``GET /2/tweets?ids=`` takes at most 100 ids
MENTIONS_RANGE = (5, 100)  # mentions and timeline ``max_results``
SEARCH_RANGE = (10, 100)  # search recent ``max_results``


def clamp(value: int, bounds: tuple[int, int]) -> int:
    """Clamp ``value`` into the inclusive ``bounds`` an endpoint accepts."""
    return max(bounds[0], min(value, bounds[1]))


@dataclass(frozen=True, slots=True)
class XPost:
    """One post as the read endpoints return it (only what auto-response needs).

    Attributes:
        id: Post id.
        text: Post text as X sends it.
        author_id: Id of the author's account.
        conversation_id: Id of the root post of the thread.
        created_at: ISO timestamp, when requested.
        lang: Language code detected by X.
        parent_id: Id of the post this one replies to (``replied_to`` reference).
        mentions: Lowercase usernames of ``entities.mentions``.
        reply_count: ``public_metrics.reply_count`` (UNVERIFIED name).
    """

    id: str
    text: str
    author_id: str
    conversation_id: str
    created_at: str | None
    lang: str | None
    parent_id: str | None
    mentions: tuple[str, ...]
    reply_count: int | None

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form; :meth:`from_dict` restores it."""
        return {
            "id": self.id,
            "text": self.text,
            "author_id": self.author_id,
            "conversation_id": self.conversation_id,
            "created_at": self.created_at,
            "lang": self.lang,
            "parent_id": self.parent_id,
            "mentions": list(self.mentions),
            "reply_count": self.reply_count,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Self:
        """Inverse of :meth:`to_dict`.

        Args:
            d: Output of :meth:`to_dict` (after a JSON round trip).

        Returns:
            The post.
        """
        return cls(
            id=d["id"],
            text=d["text"],
            author_id=d["author_id"],
            conversation_id=d["conversation_id"],
            created_at=d.get("created_at"),
            lang=d.get("lang"),
            parent_id=d.get("parent_id"),
            mentions=tuple(d.get("mentions") or ()),
            reply_count=d.get("reply_count"),
        )


@dataclass(frozen=True, slots=True)
class XUser:
    """An account: id, username and follower count (``None`` when X did not send it)."""

    id: str
    username: str
    followers: int | None


@dataclass(frozen=True, slots=True)
class XPage:
    """One page of posts; ``next_token`` is set while more pages follow, ``newest_id`` is None when empty."""

    posts: tuple[XPost, ...]
    newest_id: str | None
    next_token: str | None


def _int_or_none(value: object) -> int | None:
    """``value`` when it is a real integer (not a bool), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value: object) -> dict[str, Any]:
    """``value`` when it is an object, else ``{}`` (X sent something else: treat it as missing)."""
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[dict[str, Any]]:
    """The object items of ``value`` when it is a list; anything else, and the other items, are dropped."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _post(raw: dict[str, Any]) -> XPost | None:
    """Map one tweet object, or ``None`` when it has no id; a malformed part is treated as missing."""
    post_id = str(raw.get("id") or "")
    if not post_id:
        return None
    parent = next(
        (str(r["id"]) for r in _dicts(raw.get("referenced_tweets")) if r.get("type") == "replied_to" and r.get("id")),
        None,
    )
    mentions = tuple(
        m["username"].lower()
        for m in _dicts(_dict(raw.get("entities")).get("mentions"))
        if isinstance(m.get("username"), str) and m["username"]
    )
    metrics = _dict(raw.get("public_metrics"))
    return XPost(
        id=post_id,
        text=str(raw.get("text") or ""),
        author_id=str(raw.get("author_id") or ""),
        conversation_id=str(raw.get("conversation_id") or post_id),
        created_at=raw.get("created_at") or None,
        lang=raw.get("lang") or None,
        parent_id=parent,
        mentions=mentions,
        reply_count=_int_or_none(metrics.get("reply_count")),
    )


def parse_posts(payload: dict[str, Any]) -> tuple[XPost, ...]:
    """Posts of a ``data`` list (``GET /2/tweets?ids=``); a missing ``data`` gives ``()``.

    Args:
        payload: Decoded JSON response.

    Returns:
        The posts, in response order; entries without an id are dropped.
    """
    data = payload.get("data")
    if not isinstance(data, list):
        return ()
    return tuple(p for raw in data if isinstance(raw, dict) and (p := _post(raw)) is not None)


def parse_page(payload: dict[str, Any]) -> XPage:
    """Parse a mentions, timeline or search response.

    Args:
        payload: Decoded JSON response.

    Returns:
        The page; with no ``data`` the page is empty and ``newest_id`` is ``None``.
    """
    meta = _dict(payload.get("meta"))
    posts = parse_posts(payload)
    newest = meta.get("newest_id")
    token = meta.get("next_token")
    return XPage(posts, str(newest) if posts and newest else None, str(token) if token else None)


def parse_user(payload: dict[str, Any]) -> XUser:
    """Parse ``GET /2/users/:id``.

    Args:
        payload: Decoded JSON response.

    Returns:
        The user.

    Raises:
        PlatformError: The response has no user object.
    """
    data = payload.get("data")
    if not isinstance(data, dict) or not data.get("id"):
        raise PlatformError("X returned an unexpected response (no user)")
    return XUser(
        id=str(data["id"]),
        username=str(data.get("username") or ""),
        followers=_int_or_none(_dict(data.get("public_metrics")).get("followers_count")),
    )
