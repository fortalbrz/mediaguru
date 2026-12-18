"""Persistent state of ``mediaguru auto_response``: the mentions cursor, the author cache and the work queue.

Three files live under ``<data_dir>``: ``x_mentions_cursor.json`` (:class:`CursorStore`), ``x_users.json``
(:class:`UserCache`) and ``auto_response/state.json`` (:class:`AutoState`). Every write is atomic
(:func:`write_json_atomic`). A dry run (``persist=False``) keeps everything in memory and writes nothing.

One process at a time: :class:`InstanceLock` (an OS lock on ``auto_response/.lock``, released by the OS when the
process dies) keeps two ``auto_response`` runs on one data folder from answering the same comment twice or
overwriting each other's state.

A wrong cursor or user cache only costs a warning and is treated as empty; a corrupt ``state.json`` raises
:class:`~mediaguru.errors.ConfigError`, because answering twice (or never) is worse than stopping.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Self

from mediaguru.errors import ConfigError
from mediaguru.platforms.x_read import XPost, XUser

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

USER_TTL = 30 * 86400  # seconds an author profile is reused
STATUSES = frozenset({"sending", "replied", "skipped", "failed"})
UNKNOWN_REASON = "unknown outcome after a crash"
X_EPOCH_MS = 1288834974657  # 2010-11-04: the origin of X's snowflake ids (milliseconds since the Unix epoch)
MIN_POST_ID = 1 << 22  # the smallest id that decodes to a time after that origin


def write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    """Write ``payload`` atomically and durably (temp file in the same folder, fsync, then rename).

    A failed write leaves the old file in place and no temp file behind.

    Args:
        path: Target file; its folder is created when missing.
        payload: JSON-serialisable mapping.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class InstanceLock:
    """An exclusive OS lock on a file, held until :meth:`release` (or until the process dies).

    ``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere: the OS drops the lock when the process ends, so a crash
    leaves nothing stale. Two ``InstanceLock`` objects on one file exclude each other even inside one process; use
    :func:`hold_instance_lock` where the same process may ask twice.
    """

    def __init__(self, path: Path) -> None:
        """Create the lock (nothing is taken yet).

        Args:
            path: The lock file; its folder is created when needed.
        """
        self._path = path
        self._handle: IO[bytes] | None = None

    def acquire(self) -> None:
        """Take the lock without waiting.

        Raises:
            ConfigError: Another ``auto_response`` holds it; the message names the data folder.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._path.open("a+b")
        try:
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise ConfigError(f"another auto_response is running on {self._path.parent.parent}") from exc  # noqa: EM102, TRY003
        self._handle = handle

    def release(self) -> None:
        """Give the lock back (does nothing when it is not held)."""
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()  # also drops a ``flock``

    def __enter__(self) -> Self:
        """Take the lock."""
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Give the lock back."""
        self.release()


def lock_path_for(data_dir: Path) -> Path:
    """The single-instance lock file of ``data_dir`` (the same as :attr:`AutoState.lock_path`)."""
    return data_dir / "auto_response" / ".lock"


_HELD: set[Path] = set()  # lock files this process holds through :func:`hold_instance_lock`


@contextmanager
def hold_instance_lock(path: Path) -> Generator[None]:
    """Hold the lock on ``path`` for the block, unless this process already holds it (then do nothing).

    The CLI takes it for the whole command; ``run_cycle`` and ``run_forever`` take it for SDK callers, and find it held
    when the CLI called them. Process-wide and not thread-safe: one event loop per process is the supported shape.

    Args:
        path: The lock file (:attr:`AutoState.lock_path`).

    Yields:
        Nothing.
    """
    key = path.resolve()
    if key in _HELD:
        yield
        return
    with InstanceLock(path):
        _HELD.add(key)
        try:
            yield
        finally:
            _HELD.discard(key)


def snowflake_at(seconds: float) -> str:
    """The first post id X could hand out at ``seconds`` (Unix time): the timestamp part of a snowflake id.

    A mentions ``since_id`` must look like a real post id, so an account with no mention starts from this value.

    Args:
        seconds: Unix time.

    Returns:
        The id, as a string of digits.
    """
    return str((int(seconds * 1000) - X_EPOCH_MS) << 22)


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
        self._done: dict[
            str, dict[str, Any]
        ] = {}  # never pruned: the --since-id rewind is only safe if it keeps every id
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
        # ``done`` is never pruned: the ``--since-id`` rewind only stays safe because every id ever handled stays here.
        self._done = {str(k): self._entry(v) for k, v in done.items()}
        for done_id in self._done:  # a crash between "recorded" and "saved without the queue entry"
            self._queue.pop(done_id, None)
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
    def _entry(raw: dict[str, Any]) -> dict[str, Any]:
        """A ``done`` entry as stored, with a missing or empty status read as ``failed`` (the outcome is unknown)."""
        entry = dict(raw)
        if not isinstance(entry.get("status"), str) or not entry["status"]:
            entry["status"] = "failed"
        return entry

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

    @property
    def persistent(self) -> bool:
        """Whether :meth:`save` writes (``False`` for a dry run)."""
        return self._persist

    @property
    def lock_path(self) -> Path:
        """The single-instance lock file, beside ``state.json`` (see :class:`InstanceLock`)."""
        return lock_path_for(self._path.parent.parent)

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

    def requeue(self, comment: XPost, *, attempts: int = 0) -> None:
        """Undo ``mark(..., "sending")`` of a comment whose marker could not be saved: it is queued again.

        Args:
            comment: The comment that was marked ``sending`` (nothing was posted).
            attempts: Its failed attempts before the marker, restored as they were.
        """
        if self.status(comment.id) != "sending":
            return
        del self._done[comment.id]
        self._queue[comment.id] = comment
        if attempts:
            self.prepare_attempts[comment.id] = attempts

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

    def mark(  # noqa: PLR0913
        self,
        comment_id: str,
        status: str,
        *,
        reason: str | None = None,
        reply_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        """Record the outcome of a comment and remove it from the queue.

        Args:
            comment_id: The comment's post id.
            status: One of ``sending``, ``replied``, ``skipped``, ``failed``.
            reason: Why it was skipped or failed.
            reply_id: Id of our reply when posted.
            conversation_id: Conversation of the comment, stored with ``sending`` so that a recovery after a crash can
                count the reply that may have gone out against the depth limit.

        Raises:
            ValueError: ``status`` is not one of the four.
        """
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")  # noqa: EM102, TRY003
        self._queue.pop(comment_id, None)
        self.prepare_attempts.pop(comment_id, None)
        entry: dict[str, Any] = {
            "status": status,
            "reason": reason,
            "reply_id": reply_id,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        if conversation_id is not None:
            entry["conversation_id"] = conversation_id
        self._done[comment_id] = entry

    def recover_unknown(self) -> list[str]:
        """Turn every ``sending`` comment (a crash between the POST and its record) into ``failed``.

        The reply may be public, so it counts against the depth limit of its conversation (when the entry knows it).

        Returns:
            The ids that were changed.
        """
        ids = [cid for cid, entry in self._done.items() if entry.get("status") == "sending"]
        for cid in ids:
            conversation = self._done[cid].get("conversation_id")
            if isinstance(conversation, str):
                self.bump_thread(conversation)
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
