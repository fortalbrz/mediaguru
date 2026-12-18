"""Persistent state of ``mediaguru auto_response``: the mentions cursor, the author cache and the work queue.

Three files live under ``<data_dir>``: ``x_mentions_cursor.json`` (:class:`CursorStore`), ``x_users.json``
(:class:`UserCache`) and ``auto_response/state.json`` (:class:`AutoState`). Every write is atomic
(:func:`write_json_atomic`). A dry run (``persist=False``) keeps everything in memory and writes nothing.

A wrong cursor or user cache only costs a warning and is treated as empty; a corrupt ``state.json`` raises
:class:`~mediaguru.errors.ConfigError`, because answering twice (or never) is worse than stopping.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from mediaguru.errors import ConfigError
from mediaguru.platforms.x_read import XPost, XUser

logger = logging.getLogger(__name__)

USER_TTL = 30 * 86400  # seconds an author profile is reused
STATUSES = frozenset({"sending", "replied", "skipped", "failed"})
UNKNOWN_REASON = "unknown outcome after a crash"


def write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    """Write ``payload`` atomically (temp file in the same folder, then rename).

    Args:
        path: Target file; its folder is created when missing.
        payload: JSON-serialisable mapping.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_object(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or ``None`` when the file does not exist.

    An unreadable file, invalid JSON (``ValueError``) or a JSON value that is not an object (``TypeError``) propagate.
    """
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise TypeError("expected a JSON object")  # noqa: EM101, TRY003
    return data


def _as_int(value: str) -> int:
    """Post ids compare as integers (``"9"`` is older than ``"10"``)."""
    return int(value)


def _read_cursor(path: Path) -> str | None:
    """The ``since_id`` stored in ``path`` (``None`` when there is none); a wrong shape raises like ``_read_object``."""
    data = _read_object(path)
    value = None if data is None else data.get("since_id")
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("since_id is not a string")  # noqa: EM101, TRY003
    _as_int(value)
    return value


def _read_users(path: Path) -> dict[str, dict[str, Any]]:
    """The well-formed entries of the user cache in ``path`` (``{}`` when missing); a wrong shape raises."""
    users = (_read_object(path) or {}).get("users") or {}
    if not isinstance(users, dict):
        raise TypeError("users is not an object")  # noqa: EM101, TRY003
    return {str(k): v for k, v in users.items() if isinstance(v, dict)}


class CursorStore:
    """The id of the newest mention already seen (``since_id``), kept in a small JSON file."""

    def __init__(self, path: Path, *, persist: bool = True) -> None:
        """Create the store.

        Args:
            path: Cursor file (``x_mentions_cursor.json``).
            persist: ``False`` for a dry run: :meth:`advance` writes nothing.
        """
        self._path = path
        self._persist = persist

    def get(self) -> str | None:
        """The stored cursor, or ``None`` when there is none or the file is unreadable (a warning is logged)."""
        try:
            return _read_cursor(self._path)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("ignoring the unreadable cursor file %s: %s", self._path, exc)
            return None

    def advance(self, newest_id: str) -> None:
        """Move the cursor to ``newest_id`` when that is newer (by integer value) than the stored one.

        Args:
            newest_id: Id of the newest post just seen. Nothing is written when ``persist`` is off.
        """
        if not self._persist:
            return
        current = self.get()
        if current is not None and _as_int(newest_id) <= _as_int(current):
            return
        write_json_atomic(self._path, {"since_id": newest_id})


class UserCache:
    """Author profiles (id, username, followers) reused for ``ttl`` seconds, kept in a JSON file."""

    def __init__(
        self,
        path: Path,
        *,
        persist: bool = True,
        now: Callable[[], float] = time.time,
        ttl: float = USER_TTL,
    ) -> None:
        """Create the cache.

        Args:
            path: Cache file (``x_users.json``).
            persist: ``False`` for a dry run: :meth:`put` keeps the user in memory only.
            now: Clock in seconds (injected by tests).
            ttl: Seconds after which an entry is stale.
        """
        self._path = path
        self._persist = persist
        self._now = now
        self._ttl = ttl
        self._entries: dict[str, dict[str, Any]] | None = None

    def _load(self) -> dict[str, dict[str, Any]]:
        """Entries of the file, read once; an unreadable file is empty (a warning is logged)."""
        if self._entries is None:
            try:
                self._entries = _read_users(self._path)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("ignoring the unreadable user cache %s: %s", self._path, exc)
                self._entries = {}
        return self._entries

    def get(self, author_id: str) -> XUser | None:
        """The cached user, or ``None`` when unknown or older than ``ttl``.

        Args:
            author_id: Account id.

        Returns:
            The user, or ``None``.
        """
        entry = self._load().get(author_id)
        if entry is None:
            return None
        at, username, followers = entry.get("at"), entry.get("username"), entry.get("followers")
        if not isinstance(at, int | float) or not isinstance(username, str):
            return None
        if self._now() - at > self._ttl:
            return None
        return XUser(author_id, username, followers if isinstance(followers, int) else None)

    def put(self, user: XUser) -> None:
        """Remember ``user`` now; written to disk unless ``persist`` is off.

        Args:
            user: The profile to cache.
        """
        entries = self._load()
        entries[user.id] = {"username": user.username, "followers": user.followers, "at": self._now()}
        if self._persist:
            write_json_atomic(self._path, {"users": entries})


class AutoState:
    """Queue, outcomes and counters of the auto-response run, saved to ``auto_response/state.json``.

    Attributes:
        me: ``{"id": ..., "username": ...}`` of our account once resolved, else ``None``.
        reply_counts: Last seen ``reply_count`` per post id (timeline source).
        timeline_started: ``True`` once the timeline source has taken its first snapshot.
        truncated_polls: Consecutive mentions polls that stopped at the page cap with more pages pending.
        search_attempts: Consecutive polls in which the conversation search of a timeline post came back incomplete.
        prepare_attempts: Failed attempts so far, per queued comment, to prepare a reply (transient errors only).
    """

    def __init__(self, path: Path, *, persist: bool = True) -> None:
        """Create an empty state; use :meth:`open` to load one.

        Args:
            path: ``state.json`` location.
            persist: ``False`` for a dry run: :meth:`save` writes nothing.
        """
        self._path = path
        self._persist = persist
        self.me: dict[str, str] | None = None
        self.reply_counts: dict[str, int] = {}
        self.timeline_started = False
        self.truncated_polls = 0
        self.search_attempts: dict[str, int] = {}
        self.prepare_attempts: dict[str, int] = {}
        self._queue: dict[str, XPost] = {}
        self._done: dict[str, dict[str, Any]] = {}
        self._threads: dict[str, int] = {}
        self._tweets: dict[str, XPost] = {}

    @classmethod
    def open(cls, data_dir: Path, *, persist: bool = True) -> Self:
        """Load ``<data_dir>/auto_response/state.json`` (a missing file is an empty state).

        Args:
            data_dir: The data folder.
            persist: ``False`` for a dry run: the state is read but never written.

        Returns:
            The state.

        Raises:
            ConfigError: The file is corrupt or unreadable; the message names it.
        """
        path = data_dir / "auto_response" / "state.json"
        state = cls(path, persist=persist)
        try:
            data = _read_object(path)
            if data is not None:
                state._load(data)  # noqa: SLF001
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ConfigError(f"cannot read the auto-response state {path}: {exc}; fix or remove it") from exc  # noqa: EM102, TRY003
        return state

    def _load(self, data: dict[str, Any]) -> None:
        """Fill the fields from a decoded file; raises ``TypeError``/``ValueError``/``KeyError`` on a bad shape."""
        me = data.get("me")
        if me is not None:
            if not isinstance(me, dict) or not all(isinstance(me.get(k), str) for k in ("id", "username")):
                raise TypeError("me must have a string id and username")  # noqa: EM101, TRY003
            self.me = {"id": me["id"], "username": me["username"]}
        queue = data.get("queue") or []
        if not isinstance(queue, list):
            raise TypeError("queue must be a list")  # noqa: EM101, TRY003
        for raw in queue:
            post = XPost.from_dict(raw)
            _as_int(post.id)
            self._queue[post.id] = post
        done = data.get("done") or {}
        if not isinstance(done, dict) or not all(isinstance(v, dict) for v in done.values()):
            raise TypeError("done must map ids to objects")  # noqa: EM101, TRY003
        self._done = {str(k): dict(v) for k, v in done.items()}
        self._threads = self._int_map(data.get("threads"), "threads")
        self.reply_counts = self._int_map(data.get("reply_counts"), "reply_counts")
        self.timeline_started = bool(data.get("timeline_started"))
        polls = data.get("truncated_polls", 0)
        if not isinstance(polls, int) or isinstance(polls, bool) or polls < 0:
            raise TypeError("truncated_polls must be a non-negative integer")  # noqa: EM101, TRY003
        self.truncated_polls = polls
        self.search_attempts = self._int_map(data.get("search_attempts"), "search_attempts")
        self.prepare_attempts = self._int_map(data.get("prepare_attempts"), "prepare_attempts")
        tweets = data.get("tweets") or {}
        if not isinstance(tweets, dict):
            raise TypeError("tweets must be an object")  # noqa: EM101, TRY003
        self._tweets = {str(k): XPost.from_dict(v) for k, v in tweets.items()}

    @staticmethod
    def _int_map(value: object, name: str) -> dict[str, int]:
        """``value`` as ``{str: int}``; ``None`` is empty; anything else is a ``TypeError``."""
        if value is None:
            return {}
        if not isinstance(value, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) for v in value.values()
        ):
            raise TypeError(f"{name} must map ids to integers")  # noqa: EM102, TRY003
        return {str(k): v for k, v in value.items()}

    def save(self) -> None:
        """Write the state atomically; does nothing when ``persist`` is off."""
        if not self._persist:
            return
        write_json_atomic(
            self._path,
            {
                "me": self.me,
                "queue": [p.to_dict() for p in self._queue.values()],
                "done": self._done,
                "threads": self._threads,
                "reply_counts": self.reply_counts,
                "timeline_started": self.timeline_started,
                "truncated_polls": self.truncated_polls,
                "search_attempts": self.search_attempts,
                "prepare_attempts": self.prepare_attempts,
                "tweets": {k: p.to_dict() for k, p in self._tweets.items()},
            },
        )

    def set_me(self, user_id: str, username: str) -> None:
        """Remember our own account.

        Args:
            user_id: Our account id.
            username: Our username.
        """
        self.me = {"id": user_id, "username": username}

    def enqueue(self, posts: Sequence[XPost]) -> int:
        """Queue the posts not already queued or done.

        Args:
            posts: Candidate comments.

        Returns:
            How many were added.
        """
        added = 0
        for post in posts:
            if post.id in self._queue or post.id in self._done:
                continue
            self._queue[post.id] = post
            added += 1
        return added

    def next_pending(self, skip: Collection[str] = ()) -> XPost | None:
        """The queued post with the lowest id (the oldest) that is not in ``skip``.

        Args:
            skip: Ids to pass over (comments deferred in this cycle).

        Returns:
            The post, or ``None`` when nothing else is queued.
        """
        ids = [cid for cid in self._queue if cid not in skip]
        return self._queue[min(ids, key=_as_int)] if ids else None

    def bump_attempt(self, comment_id: str) -> int:
        """Count one more failed attempt to prepare the reply to a comment.

        Args:
            comment_id: The comment's post id.

        Returns:
            How many attempts have failed so far, this one included.
        """
        self.prepare_attempts[comment_id] = self.prepare_attempts.get(comment_id, 0) + 1
        return self.prepare_attempts[comment_id]

    def status(self, comment_id: str) -> str | None:
        """Final or in-flight status of a comment (``sending``, ``replied``, ``skipped``, ``failed``), else ``None``."""
        entry = self._done.get(comment_id)
        return None if entry is None else str(entry["status"])

    def mark(self, comment_id: str, status: str, *, reason: str | None = None, reply_id: str | None = None) -> None:
        """Record the outcome of a comment and remove it from the queue.

        Args:
            comment_id: The comment's post id.
            status: One of ``sending``, ``replied``, ``skipped``, ``failed``.
            reason: Why it was skipped or failed.
            reply_id: Id of our reply when posted.

        Raises:
            ValueError: ``status`` is not one of the four.
        """
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")  # noqa: EM102, TRY003
        self._queue.pop(comment_id, None)
        self.prepare_attempts.pop(comment_id, None)
        self._done[comment_id] = {
            "status": status,
            "reason": reason,
            "reply_id": reply_id,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
        }

    def recover_unknown(self) -> list[str]:
        """Turn every ``sending`` comment (a crash between the POST and its record) into ``failed``.

        Returns:
            The ids that were changed.
        """
        ids = [cid for cid, entry in self._done.items() if entry.get("status") == "sending"]
        for cid in ids:
            self.mark(cid, "failed", reason=UNKNOWN_REASON)
        return ids

    def replies_in(self, conversation_id: str) -> int:
        """How many replies we sent in the thread."""
        return self._threads.get(conversation_id, 0)

    def bump_thread(self, conversation_id: str) -> None:
        """Count one more reply of ours in the thread."""
        self._threads[conversation_id] = self.replies_in(conversation_id) + 1

    def remember(self, post: XPost) -> None:
        """Cache a post fetched while building a thread."""
        self._tweets[post.id] = post

    def recall(self, post_id: str) -> XPost | None:
        """The cached post, or ``None``."""
        return self._tweets.get(post_id)
