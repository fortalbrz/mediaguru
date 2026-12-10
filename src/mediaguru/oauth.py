"""OAuth helpers: PKCE/state generation and the one-shot loopback callback server behind ``mediaguru auth``."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import secrets
import socket
import threading
import webbrowser
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import httpx

from mediaguru.errors import AuthError, ConfigError

if TYPE_CHECKING:
    from collections.abc import Callable

    from mediaguru.client import MediaGuru
    from mediaguru.tokens import Token

logger = logging.getLogger(__name__)

_PAGE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>mediaguru</title></head>"
    "<body style='font-family:sans-serif;max-width:32rem;margin:4rem auto'>"
    "<h2>{title}</h2><p>{body}</p></body></html>"
)
_POLL = 0.05  # seconds; how quickly server.shutdown() returns
_MAX_ERROR_LEN = 80


def new_state() -> str:
    """Return an unguessable ``state`` value (anti-CSRF).

    Returns:
        URL-safe random string (well under X's 500 character limit).
    """  # noqa: E501
    return secrets.token_urlsafe(24)


def pkce_pair() -> tuple[str, str]:
    """Create a PKCE ``(code_verifier, code_challenge)`` pair using S256.

    Returns:
        The verifier (kept locally) and its base64url SHA-256 challenge (sent to the platform).
    """  # noqa: E501
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _page(title: str, body: str) -> bytes:
    """Render the tiny self-contained answer page (all dynamic text is escaped)."""
    return _PAGE.format(title=html.escape(title), body=html.escape(body)).encode("utf-8")


def _make_handler(
    path: str, state: str, deliver: Callable[[tuple[str, str] | AuthError], None]
) -> type[BaseHTTPRequestHandler]:
    """Build the request handler: GET ``path`` only; hands the outcome to ``deliver`` (any thread)."""  # noqa: E501

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path != path:
                self._send(404, "Not found", "Nothing here.")
                return
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            # Only a request carrying the right state may end the flow; anything else is noise (or an attack)
            # and must not let a local process abort the user's authorization.
            got = q.get("state", "")
            matches = bool(got) and secrets.compare_digest(got.encode(), state.encode())
            if not matches:
                self._send(400, "Bad request", "Missing or invalid state.")
            elif "error" in q:
                deliver(AuthError(f"authorization denied: {q['error'][:_MAX_ERROR_LEN]}"))
                self._send(400, "Authorization failed", "Access was not granted. Return to the terminal.")  # noqa: E501
            elif not q.get("code"):
                self._send(400, "Bad request", "Missing code.")
            else:
                deliver((q["code"], q["state"]))
                self._send(200, "Authorization received", "You can close this window and return to the terminal.")  # noqa: E501

        def _send(self, status: int, title: str, body: str) -> None:
            data = _page(title, body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:  # ruff: ignore[builtin-argument-shadowing]
            """Silence the stdlib request log (the query string holds the code)."""

    return Handler


class _ExclusiveServer(ThreadingHTTPServer):
    """Loopback server that no other process can share the port with."""

    allow_reuse_address = False

    def server_bind(self) -> None:
        """Bind with exclusive use on Windows (SO_REUSEADDR there lets another process hijack the port)."""  # noqa: E501
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


def _bind(mg: MediaGuru, platform: str, handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:  # noqa: E501
    """Bind the loopback server to the host/port of the redirect URI."""
    uri = urlsplit(mg.settings.redirect_uri(platform))
    try:
        host, port = uri.hostname, uri.port or 80
    except ValueError as exc:
        raise ConfigError(f"invalid port in the redirect URI: {exc}") from exc  # noqa: TRY003
    if uri.scheme != "http" or not host:
        raise ConfigError(f"the local callback server needs an http redirect URI, got {uri.scheme or 'none'}://")  # noqa: TRY003
    try:
        server = _ExclusiveServer((host, port), handler)
    except (OSError, OverflowError) as exc:
        raise ConfigError(f"cannot listen on {host}:{port} for the OAuth callback: {exc}") from exc  # noqa: TRY003
    server.daemon_threads = True
    return server


async def run_local_auth(
    mg: MediaGuru,
    platform: str,
    *,
    open_browser: bool = True,
    timeout: float = 300.0,  # public API; enforced with asyncio.wait_for below  # ruff: ignore[async-function-with-timeout]
    on_url: Callable[[str], None] | None = None,
) -> Token:
    """Authorize ``platform`` without any server of your own: loopback callback + browser.

    When ``<PLATFORM>_AUTHORIZED_REDIRECT_URL`` is set the redirect is served by the FastAPI server
    instead (see :func:`run_server_auth`). Otherwise this starts a one-shot HTTP server on the
    host/port of ``mg.settings.redirect_uri(platform)``, prints/opens the authorization URL
    from ``mg.begin_auth(platform)``, waits for ``/<platform>/auth?code=&state=`` (or an ``error``
    parameter), answers with a small HTML page and completes via ``mg.acomplete_auth``.

    Args:
        mg: Client whose settings and token store are used.
        platform: ``"x"`` or ``"linkedin"``.
        open_browser: Open the default browser (otherwise only the URL is reported via
            ``on_url`` and the log).
        timeout: Seconds to wait for the redirect.
        on_url: Called with the authorization URL (the CLI prints it so it can be pasted manually).

    Returns:
        The stored token.

    Raises:
        ConfigError: Credentials missing or the redirect URI cannot be bound.
        AuthError: Timeout, user denied access, state mismatch or the code was rejected.
    """  # ruff: ignore[docstring-extraneous-exception]
    if mg.settings.redirect_override(platform):
        return await run_server_auth(mg, platform, open_browser=open_browser, timeout=timeout, on_url=on_url)
    req = mg.begin_auth(platform)
    loop = asyncio.get_running_loop()
    outcome: asyncio.Future[tuple[str, str] | AuthError] = loop.create_future()

    def deliver(value: tuple[str, str] | AuthError) -> None:
        def _set() -> None:
            if not outcome.done():
                outcome.set_result(value)

        try:
            loop.call_soon_threadsafe(_set)
        except RuntimeError:  # loop already closed
            logger.debug("OAuth callback arrived after the loop closed")

    path = urlsplit(mg.settings.redirect_uri(platform)).path
    server = _bind(mg, platform, _make_handler(path, req.state, deliver))
    thread = threading.Thread(target=server.serve_forever, args=(_POLL,), name="mediaguru-oauth", daemon=True)
    thread.start()
    try:
        await _announce(req.url, platform, open_browser=open_browser, on_url=on_url)
        try:
            result = await asyncio.wait_for(outcome, timeout)
        except TimeoutError as exc:
            raise AuthError(f"timed out after {timeout:g}s waiting for the {platform} authorization") from exc  # noqa: E501, TRY003
        if isinstance(result, AuthError):
            raise result
        return await mg.acomplete_auth(platform, *result)
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=2)


LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_POLL_TOKEN = 0.5
_SERVER_READY = 5.0


def _is_our_server(origin: str) -> bool:
    """True when a mediaguru server answers ``GET <origin>/health``."""
    try:
        resp = httpx.get(f"{origin}/health", timeout=1.5, follow_redirects=False)
        body = resp.json()
    except (httpx.HTTPError, ValueError):
        return False
    return (
        resp.status_code == httpx.codes.OK and isinstance(body, dict) and body.get("ok") is True and "version" in body  # noqa: E501
    )


def _start_api_server(mg: MediaGuru, host: str, port: int) -> Callable[[], None]:
    """Serve the FastAPI app on ``host:port`` in a background thread, sharing ``mg`` (so OAuth state is shared).

    Returns:
        ``close()`` that stops it.

    Raises:
        ConfigError: The ``api`` extra is missing, or the port is taken by something else.
    """  # noqa: E501
    from mediaguru.server.serve import make_server  # noqa: PLC0415

    try:
        server, close = make_server("api", replace(mg.settings, host=host, port=port), mg=mg, port=port)
    except OSError as exc:
        raise ConfigError(f"cannot listen on {host}:{port} for the OAuth redirect: {exc}") from exc  # noqa: TRY003
    threading.Thread(target=server.run, name="mediaguru-oauth-api", daemon=True).start()
    return close


async def run_server_auth(
    mg: MediaGuru,
    platform: str,
    *,
    open_browser: bool = True,
    timeout: float = 300.0,  # public API; enforced by the poll deadline  # ruff: ignore[async-function-with-timeout]
    on_url: Callable[[str], None] | None = None,
) -> Token:
    """Authorize ``platform`` through the FastAPI server at ``<PLATFORM>_AUTHORIZED_REDIRECT_URL``.

    The redirect URL (exactly what is registered in the developer console) is served by the FastAPI app: the flow
    starts by opening that URL without parameters and ends when the provider redirects back to it. If no mediaguru
    server answers ``/health`` on that origin, one is started on its host and port (loopback and ``http`` only)
    and stopped again afterwards; a server that is already running is reused and left running, its token store
    must be the same ``tokens.json``.

    Args:
        mg: Client whose settings and token store are used.
        platform: ``"x"`` or ``"linkedin"``.
        open_browser: Open the default browser (otherwise only the URL is reported via ``on_url`` and the log).
        timeout: Seconds to wait for the authorization to finish.
        on_url: Called with the URL that starts the flow (never contains the API key).

    Returns:
        The stored token.

    Raises:
        ConfigError: Credentials missing, the redirect URL is not a local http URL, the ``api`` extra is not
            installed, or the port is taken by another program.
        AuthError: Timeout before the token appeared.
    """  # ruff: ignore[docstring-extraneous-exception]  (AuthError comes from _wait_for_token)
    mg.settings.credentials(platform)  # fail fast: the server route would only answer an HTML error page
    uri = urlsplit(mg.settings.redirect_uri(platform))
    host = (uri.hostname or "").lower()
    origin = f"{uri.scheme}://{uri.netloc}"
    if host not in LOOPBACK or uri.scheme != "http":
        raise ConfigError(  # noqa: TRY003
            f"{origin} is not a local http URL: open {mg.settings.redirect_uri(platform)} on the server that hosts it"  # noqa: E501
        )
    before = mg.store.stored(platform)
    close: Callable[[], None] | None = None
    if not await asyncio.to_thread(_is_our_server, origin):
        close = _start_api_server(mg, host, uri.port or 80)
    try:
        await _wait_ready(origin)
        start = f"{origin}{uri.path}"
        key = mg.settings.env.get("MEDIAGURU_API_KEY")
        await _announce(
            f"{start}?key={key}" if key else start,  # the key goes to the browser only, never to the log or callback  # noqa: E501
            platform,
            open_browser=open_browser,
            on_url=on_url,
            log_url=start,
        )
        return await _wait_for_token(mg, platform, before, timeout)
    finally:
        if close is not None:
            close()


async def _wait_ready(origin: str) -> None:
    """Wait until the server answers ``/health`` (it may have just been started)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SERVER_READY
    while not await asyncio.to_thread(_is_our_server, origin):
        if loop.time() > deadline:
            raise ConfigError(f"no mediaguru server answers {origin}/health (is the port used by another program?)")  # noqa: E501, TRY003
        await asyncio.sleep(0.1)


async def _wait_for_token(mg: MediaGuru, platform: str, before: Token | None, limit: float) -> Token:
    """Poll ``tokens.json`` until the server stored a new token for ``platform`` (``limit`` seconds at most)."""
    try:
        async with asyncio.timeout(limit):
            while True:
                current = mg.store.stored(platform)
                if current is not None and (before is None or current.access_token != before.access_token):
                    return current
                await asyncio.sleep(_POLL_TOKEN)
    except TimeoutError as exc:
        raise AuthError(f"timed out after {limit:g}s waiting for the {platform} authorization") from exc  # noqa: E501, TRY003


async def _announce(
    url: str,
    platform: str,
    *,
    open_browser: bool,
    on_url: Callable[[str], None] | None,
    log_url: str | None = None,
) -> None:
    """Hand the authorization URL to the callback, the log and (optionally) the browser.

    Args:
        url: URL to open in the browser (may carry the API key as ``?key=``).
        platform: ``"x"`` or ``"linkedin"``.
        open_browser: Open the default browser.
        on_url: Called with ``log_url or url``.
        log_url: Secret-free form of ``url`` for the callback and the log (default ``url``).
    """  # noqa: E501
    shown = log_url or url
    if on_url is not None:
        on_url(shown)
    if open_browser:
        opened = await asyncio.to_thread(webbrowser.open, url)
        if opened:
            logger.info("opened the browser to authorize %s", platform)
            return
        logger.warning("could not open a browser; open this URL manually: %s", shown)
    else:
        logger.info("authorize %s by opening: %s", platform, shown)
