"""``MediaGuru``: the one object the SDK, CLI, API and MCP server all use.

Async-first (``apost``); every async method has a blocking twin without the leading ``a`` for scripts
(``post``). Platforms are published to **concurrently**; a failure on one never stops the others
(AGENTS.md section 3): the outcome is a ``Report`` of ``PostResult`` sentinels.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import httpx

from mediaguru import platforms
from mediaguru.config import Settings
from mediaguru.errors import AuthError, MediaGuruError, PlatformError, ValidationError
from mediaguru.history import History
from mediaguru.models import Media, Post, PostResult, Report, Visibility
from mediaguru.tokens import Token, TokenStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from mediaguru.platforms.base import AuthRequest, Platform

logger = logging.getLogger(__name__)

T = TypeVar("T")
HTTP_UNAUTHORIZED = 401
PENDING_TTL = 600  # seconds an authorization attempt stays valid
MAX_PENDING = 50  # unfinished authorization attempts remembered per instance (oldest dropped)
_REFRESH_POLL = 0.01
_REFRESH_LOCKS: dict[str, threading.Lock] = {}  # process-wide: X refresh tokens are single use


def _refresh_lock(platform: str) -> threading.Lock:
    """Return the process-wide refresh lock of ``platform`` (shared by every loop, thread and instance)."""
    return _REFRESH_LOCKS.setdefault(platform, threading.Lock())


class MediaGuru:
    """Publish to X and LinkedIn.

    OAuth attempts started with :meth:`begin_auth` are remembered **in memory, per instance**. A server
    (API/MCP) that starts the flow in one request and finishes it in the redirect request must therefore share
    one ``MediaGuru`` between both requests (and between its workers); a second instance rejects the ``state``.

    Example:
        >>> mg = MediaGuru()  # doctest: +SKIP
        >>> mg.post("Hello world", media="chart.png").ok  # doctest: +SKIP
        True
    """  # noqa: E501

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        store: TokenStore | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        """Create a client.

        Args:
            settings: Settings; default :meth:`Settings.load`.
            store: Token store; default a file store in ``settings.data_dir``.
            http: Shared HTTP client (tests inject ``httpx.MockTransport``); default one client per call.
        """  # noqa: E501
        self.settings = settings or Settings.load()
        self.store = store or TokenStore(self.settings.data_dir, self.settings.env)
        self.history = History(self.settings.data_dir)
        self._http = http
        self._platforms: dict[str, Platform] = {}
        self._pending: dict[str, tuple[str, str, float]] = {}  # state -> (platform, verifier, created)

    # ------------------------------------------------------------------ platforms

    def platform(self, name: str) -> Platform:
        """Return the (cached, stateless) platform object.

        Args:
            name: ``"x"`` or ``"linkedin"``.

        Returns:
            The platform.
        """  # noqa: E501
        if name not in self._platforms:
            self._platforms[name] = platforms.build(name, self.settings)
        return self._platforms[name]

    # ------------------------------------------------------------------ posting

    def build_post(
        self,
        text: str,
        media: str | Path | Media | Sequence[str | Path | Media] | None = None,
        *,
        alt: str | None = None,
        visibility: Visibility | str = Visibility.PUBLIC,
        reply_to: str | None = None,
    ) -> Post:
        """Turn friendly arguments into an immutable ``Post``.

        Args:
            text: Post body.
            media: One path/``Media`` or a list of them (images or one video).
            alt: Alt text applied to media that has none.
            visibility: ``PUBLIC`` or ``CONNECTIONS``.
            reply_to: Platform post id to reply to.

        Returns:
            The post.

        Raises:
            ValidationError: Missing file or unsupported media type.
        """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
        items: list[Any] = [] if media is None else [media] if isinstance(media, (str, Path, Media)) else list(media)  # noqa: E501
        built = tuple(m if isinstance(m, Media) else Media.from_path(m, alt) for m in items)
        return Post(text=text, media=built, visibility=Visibility(visibility), reply_to=reply_to)

    async def apost(  # noqa: PLR0913
        self,
        text: str | Post,
        media: str | Path | Media | Sequence[str | Path | Media] | None = None,
        *,
        to: Sequence[str] | None = None,
        alt: str | None = None,
        visibility: Visibility | str = Visibility.PUBLIC,
        dry_run: bool = False,
    ) -> Report:
        """Publish to every platform in ``to`` concurrently.

        Args:
            text: Body, or a ready ``Post``.
            media: Attachments (see :meth:`build_post`).
            to: Platforms; default ``settings.platforms``.
            alt: Alt text for media without one.
            visibility: Audience.
            dry_run: Validate (limits, credentials, token present) and send nothing.

        Returns:
            One ``PostResult`` per platform, in the order of ``to``.

        Raises:
            ConfigError: Unknown platform or missing client credentials.
            AuthError: No token for a requested platform (run ``mediaguru auth <platform>``).
            ValidationError: The post breaks a platform limit (nothing is sent anywhere).
        """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
        post = text if isinstance(text, Post) else self.build_post(text, media, alt=alt, visibility=visibility)  # noqa: E501
        if not post.text.strip() and not post.media:
            raise ValidationError("empty post: give some text or at least one media file")  # noqa: TRY003
        targets = self._targets(to)
        problems = [f"{p.title}: {msg}" for p in targets for msg in p.validate(post)]
        if problems:
            raise ValidationError("; ".join(problems))
        for p in targets:
            self._require_token(p.name)  # fatal, before anything is sent
        if dry_run:
            return Report(tuple(PostResult(p.name, ok=True, dry_run=True) for p in targets))
        async with self._client() as http:
            results = await asyncio.gather(*(self._publish_one(http, p, post) for p in targets))
        return Report(tuple(results))

    async def athread(
        self,
        text: str,
        *,
        to: Sequence[str] | None = None,
        limit: int = 280,
        dry_run: bool = False,
    ) -> list[Report]:
        """Publish a long text as a chain of replies on X (each post replies to the previous one).

        The chain stops at the first failed post; the reports made so far are returned.

        Args:
            text: Body; split on paragraph/sentence/word boundaries with ``(i/n)`` counters.
            to: Only ``["x"]`` is supported (default).
            limit: Weighted character limit of one post.
            dry_run: Validate every part and send nothing.

        Returns:
            One ``Report`` per part posted (all parts on a dry run).

        Raises:
            ValidationError: Empty text, a platform other than X, or a part breaks a limit (nothing is sent).
            AuthError: X is not authorized.
            ConfigError: X credentials are missing.
        """  # ruff: ignore[docstring-extraneous-exception]
        from mediaguru.markup import split_thread  # noqa: PLC0415
        from mediaguru.platforms.x import x_weighted_length  # noqa: PLC0415

        names = tuple(dict.fromkeys(to or ("x",)))
        if names != ("x",):
            raise ValidationError("threads are only supported on X (to=['x'])")  # noqa: TRY003
        if not text.strip():
            raise ValidationError("empty thread: give some text")  # noqa: TRY003
        chunks = split_thread(text, limit=limit, length=x_weighted_length)
        return await self.apost_thread(chunks, dry_run=dry_run)

    async def apost_thread(
        self,
        chunks: Sequence[str],
        *,
        media: str | Path | Media | Sequence[str | Path | Media] | None = None,
        alt: str | None = None,
        dry_run: bool = False,
    ) -> list[Report]:
        """Publish ready-made posts as a reply chain on X (no splitting, no counters added).

        Args:
            chunks: One text per post, in order (each must fit the X limit on its own).
            media: Attachments of the first post of the chain (see :meth:`build_post`).
            alt: Alt text for media without one.
            dry_run: Validate every post and send nothing.

        Returns:
            One ``Report`` per post sent (all of them on a dry run);
            the chain stops at the first failure.

        Raises:
            ValidationError: No posts, or a post breaks a limit (nothing is sent).
            AuthError: X is not authorized.
            ConfigError: X credentials are missing.
        """  # ruff: ignore[docstring-extraneous-exception]
        parts = [Post(text=chunk) for chunk in chunks if chunk.strip()]
        if not parts:
            raise ValidationError("empty thread: give some text")  # noqa: TRY003
        if media:
            parts[0] = self.build_post(parts[0].text, media, alt=alt)
        x = self.platform("x")
        problems = [f"part {i}: {m}" for i, part in enumerate(parts, 1) for m in x.validate(part)]
        if problems:
            raise ValidationError("; ".join(problems))
        self._require_token("x")
        reports: list[Report] = []
        previous: str | None = None
        for part in parts:
            report = await self.apost(replace(part, reply_to=previous), to=("x",), dry_run=dry_run)
            reports.append(report)
            previous = report["x"].id
            if not report.ok or (previous is None and not dry_run):
                break
        return reports

    async def adelete(self, platform: str, post_id: str) -> PostResult:
        """Delete a post this account published.

        Args:
            platform: ``"x"`` or ``"linkedin"``.
            post_id: Id from the original ``PostResult``.

        Returns:
            ``ok=True`` when deleted, otherwise a sentinel with ``error``.
        """
        p = self.platform(platform)
        self._require_token(platform)
        async with self._client() as http:
            try:
                await self._authed(http, p, lambda token: p.delete(http, token, post_id))
            except MediaGuruError as exc:
                return PostResult(platform, ok=False, id=post_id, error=str(exc))
            except Exception as exc:
                logger.exception("unexpected failure deleting on %s", platform)
                return PostResult(platform, ok=False, id=post_id, error=f"unexpected {type(exc).__name__}")
        return PostResult(platform, ok=True, id=post_id)

    async def astatus(self) -> dict[str, dict[str, object]]:
        """Report, per configured platform, whether credentials/token exist and who the account is.

        Returns:
            ``{platform: {"credentials": bool, "authorized": bool, "account": {...}|None, "error": str|None}}``.
            Never raises.
        """  # noqa: E501
        out: dict[str, dict[str, object]] = {}
        async with self._client() as http:
            for name in self.settings.platforms:
                out[name] = await self._status_one(http, name)
        return out

    async def _status_one(self, http: httpx.AsyncClient, name: str) -> dict[str, object]:
        """Status of one platform; never raises."""
        info: dict[str, object] = {"credentials": True, "authorized": False, "account": None, "error": None}
        try:
            self.settings.credentials(name)
        except MediaGuruError as exc:
            info.update(credentials=False, error=str(exc))
        if self.store.get(name) is not None:
            info["authorized"] = True
            try:
                p = self.platform(name)
                info["account"] = await self._authed(http, p, lambda token: p.whoami(http, token))
            except MediaGuruError as exc:
                info["error"] = str(exc)
            except Exception as exc:
                logger.exception("unexpected failure checking %s", name)
                info["error"] = f"unexpected {type(exc).__name__}"
        return info

    # -------------------------------------------------------------- OAuth (shared by CLI, API, MCP)

    def begin_auth(self, platform: str) -> AuthRequest:
        """Start an authorization-code flow and remember its state/verifier for :meth:`acomplete_auth`.

        Args:
            platform: ``"x"`` or ``"linkedin"``.

        Returns:
            The request; send the user's browser to ``.url``.

        Raises:
            ConfigError: Client credentials missing.
        """  # noqa: E501  # ruff: ignore[docstring-extraneous-exception]
        req = self.platform(platform).authorize()
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if now - v[2] < PENDING_TTL}
        self._pending[req.state] = (platform, req.verifier, now)
        while len(self._pending) > MAX_PENDING:
            del self._pending[next(iter(self._pending))]  # dicts keep insertion order: drop the oldest  # noqa: E501
        return req

    async def acomplete_auth(self, platform: str, code: str, state: str) -> Token:
        """Finish the flow: check ``state``, exchange ``code``, persist the token.

        Args:
            platform: ``"x"`` or ``"linkedin"``.
            code: ``code`` query parameter of the redirect.
            state: ``state`` query parameter of the redirect.

        Returns:
            The stored token (do not log or return it to remote callers).

        Raises:
            AuthError: Unknown/expired state, or the platform rejected the code.
        """
        pending = self._pending.pop(state, None)
        if pending is None or pending[0] != platform or time.time() - pending[2] >= PENDING_TTL:
            raise AuthError("unknown or expired authorization state; start again")  # noqa: TRY003
        async with self._client() as http:
            try:
                token = await self.platform(platform).exchange(http, code, pending[1])
            except AuthError:
                raise
            except MediaGuruError as exc:
                raise AuthError(str(exc)) from exc
        self.store.put(platform, token)
        return token

    async def acall(self, platform: str, op: Callable[[Platform, httpx.AsyncClient, Token], Awaitable[T]]) -> T:
        """Run ``op(platform, http, token)`` with a fresh token (one refresh and retry on HTTP 401).

        The public door for calls that are not a post (reads, replies by other pipelines). It raises ``AuthError``
        when the platform is not authorized or its token cannot be refreshed.

        Args:
            platform: ``"x"`` or ``"linkedin"``.
            op: Async callable given the platform object, the shared client and a valid token.

        Returns:
            Whatever ``op`` returns.
        """
        p = self.platform(platform)
        async with self._client() as http:
            return await self._authed(http, p, lambda token: op(p, http, token))

    # ------------------------------------------------------------------ blocking twins

    def post(self, text: str | Post, media: Any = None, **kwargs: Any) -> Report:
        """Blocking :meth:`apost` (do not call from a running event loop; use ``await apost``)."""
        return _run(self.apost(text, media, **kwargs))

    def thread(self, text: str, **kwargs: Any) -> list[Report]:
        """Blocking :meth:`athread`."""
        return _run(self.athread(text, **kwargs))

    def post_thread(self, chunks: Sequence[str], **kwargs: Any) -> list[Report]:
        """Blocking :meth:`apost_thread`."""
        return _run(self.apost_thread(chunks, **kwargs))

    def delete(self, platform: str, post_id: str) -> PostResult:
        """Blocking :meth:`adelete`."""
        return _run(self.adelete(platform, post_id))

    def status(self) -> dict[str, dict[str, object]]:
        """Blocking :meth:`astatus`."""
        return _run(self.astatus())

    def complete_auth(self, platform: str, code: str, state: str) -> Token:
        """Blocking :meth:`acomplete_auth`."""
        return _run(self.acomplete_auth(platform, code, state))

    # ------------------------------------------------------------------ internals

    def _client(self) -> _ClientScope:
        """Context manager yielding the shared client or a fresh one."""
        return _ClientScope(self._http, self.settings.timeout)

    def _targets(self, to: Sequence[str] | None) -> list[Platform]:
        """Resolve platform names (default from settings), dropping duplicates, keeping order."""
        names = tuple(dict.fromkeys(to or self.settings.platforms))
        if not names:
            raise ValidationError("no platform selected")  # noqa: TRY003
        return [self.platform(n) for n in names]

    def _require_token(self, platform: str) -> None:
        """Fail fast (raise) when ``platform`` has no token."""
        if self.store.get(platform) is None:
            raise AuthError(f"{platform} is not authorized; run `mediaguru auth {platform}`")  # noqa: TRY003

    async def _fresh_token(self, http: httpx.AsyncClient, p: Platform, *, stale: Token | None = None) -> Token:
        """Return a usable token, refreshing and persisting when needed.

        Args:
            http: Shared client.
            p: Platform.
            stale: A token the platform just rejected (HTTP 401): refresh even if it does not look expired.

        Returns:
            The token to use.

        Raises:
            AuthError: Not authorized, or expired/rejected and not refreshable.
        """  # noqa: E501
        token = self.store.get(p.name)
        if token is None:
            raise AuthError(f"{p.name} is not authorized; run `mediaguru auth {p.name}`")  # noqa: TRY003
        if not token.expired() and stale is None:
            return token
        if not token.refresh_token:
            raise AuthError(f"{p.title} token expired and cannot be refreshed; run `mediaguru auth {p.name}`")  # noqa: TRY003
        lock = _refresh_lock(p.name)
        while not lock.acquire(blocking=False):  # ruff: ignore[async-busy-wait]
            await asyncio.sleep(_REFRESH_POLL)
        try:
            current = self.store.get(p.name) or token  # another task/thread may have refreshed already
            rejected = stale is not None and current.access_token == stale.access_token
            if current.expired() or rejected:
                current = await p.refresh(http, current)
                self.store.put(p.name, current)
            return current
        finally:
            lock.release()

    async def _authed(self, http: httpx.AsyncClient, p: Platform, op: Callable[[Token], Awaitable[T]]) -> T:  # noqa: E501
        """Run ``op(token)``; on HTTP 401 with a refresh token available, refresh once and retry once.

        This covers access tokens whose age is unknown (for example ``X_ACCESS_TOKEN`` from the environment, valid
        2 hours): a 401 means "expired", not "failed".
        """  # noqa: E501
        token = await self._fresh_token(http, p)
        try:
            return await op(token)
        except PlatformError as exc:
            if exc.status != HTTP_UNAUTHORIZED or not token.refresh_token:
                raise
        return await op(await self._fresh_token(http, p, stale=token))

    async def _publish_one(self, http: httpx.AsyncClient, p: Platform, post: Post) -> PostResult:
        """Publish to one platform; every failure becomes a sentinel (non-stop batch)."""
        try:
            result = await self._authed(http, p, lambda token: p.publish(http, token, post))
        except MediaGuruError as exc:
            result = PostResult(p.name, ok=False, error=str(exc))
        except Exception as exc:
            logger.exception("unexpected failure publishing to %s", p.name)
            result = PostResult(p.name, ok=False, error=f"unexpected {type(exc).__name__}")
        self.history.record(result, post.text)
        return result


class _ClientScope:
    """``async with`` that reuses an injected client (and leaves it open) or owns a temporary one."""

    def __init__(self, shared: httpx.AsyncClient | None, timeout: float) -> None:
        self._shared = shared
        self._timeout = timeout
        self._own: httpx.AsyncClient | None = None

    async def __aenter__(self) -> httpx.AsyncClient:
        if self._shared is not None:
            return self._shared
        self._own = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        return self._own

    async def __aexit__(self, *exc: object) -> None:
        if self._own is not None:
            await self._own.aclose()


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine to completion from synchronous code."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    coro.close()
    raise RuntimeError("a loop is already running; use the async method (apost, adelete, ...) instead")  # noqa: TRY003
