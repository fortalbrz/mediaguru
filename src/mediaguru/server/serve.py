"""Run the API or MCP server under waitress.

waitress is WSGI and FastAPI/FastMCP are ASGI. The app runs on one dedicated event-loop thread, its ASGI lifespan
is entered on that loop first (FastMCP's session manager fails otherwise), and ``a2wsgi.ASGIMiddleware`` bridges
the two. Streaming responses are unsupported behind waitress, hence stateless/JSON MCP.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
from collections.abc import Callable
from importlib import import_module
from typing import Any

from mediaguru.client import MediaGuru
from mediaguru.config import Settings
from mediaguru.errors import ConfigError
from mediaguru.server import routes

logger = logging.getLogger(__name__)

KINDS = ("api", "mcp")
STARTUP_TIMEOUT = 30.0


def is_loopback(host: str) -> bool:
    """True for ``localhost`` and loopback IP literals.

    Args:
        host: Bind address.

    Returns:
        Whether only local processes can reach it.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def serve(kind: str, settings: Settings | None = None, *, mg: MediaGuru | None = None) -> None:
    """Serve the REST API or the MCP server until interrupted (blocks).

    Args:
        kind: ``"api"`` or ``"mcp"``.
        settings: Settings (default ``mg.settings`` or :meth:`Settings.load`); host/port come from here.
        mg: Existing client (default: built from the settings).

    """
    active = settings or (mg.settings if mg is not None else Settings.load())
    server, close = make_server(kind, active, mg=mg)
    # Configured host/port: waitress binds several sockets for ``localhost`` and then has no single effective_*.
    logger.info("serving %s on http://%s:%s", kind, active.host, active.port)
    try:
        server.run()
    except KeyboardInterrupt:
        logger.info("shutting down")
    finally:
        close()


def make_server(
    kind: str,
    settings: Settings | None = None,
    *,
    mg: MediaGuru | None = None,
    port: int | None = None,
) -> tuple[Any, Callable[[], None]]:
    """Build (but do not run) the waitress server.

    Args:
        kind: ``"api"`` or ``"mcp"``.
        settings: Settings; see :func:`serve`.
        mg: Existing client.
        port: Override the port (0 picks a free one; used by tests).

    Returns:
        ``(server, close)``: call ``server.run()`` to block, ``close()`` to stop everything.

    Raises:
        ConfigError: See :func:`serve`.
    """
    if kind not in KINDS:
        raise ConfigError(f"unknown server kind {kind!r}; expected one of {KINDS}")
    client, settings = routes.resolve(mg, settings)
    if not is_loopback(settings.host) and not settings.env.get(routes.API_KEY_ENV):
        raise ConfigError(
            f"host {settings.host!r} is not loopback: set {routes.API_KEY_ENV} before exposing the server"
        )
    create, serve_fn = _load(kind)
    app = create(client, settings)
    wsgi, stop_bridge = _bridge(app)
    try:
        server = serve_fn(wsgi, host=settings.host, port=settings.port if port is None else port, ident="mediaguru")
    except BaseException:
        stop_bridge()
        raise

    def close() -> None:
        server.close()
        stop_bridge()

    return server, close


def _load(kind: str) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Import the framework lazily; a missing extra becomes a ``ConfigError`` with the install hint."""
    target = "mediaguru.server.api" if kind == "api" else "mediaguru.server.mcp"
    try:
        import_module("a2wsgi")
        create_server = import_module("waitress").create_server
        module = import_module(target)
    except ImportError as exc:
        raise ConfigError(f'missing dependency {exc.name!r}: pip install "mediaguru[{kind}]"') from exc
    return (module.create_app if kind == "api" else module.create_mcp_app), create_server


def _bridge(app: Any) -> tuple[Any, Callable[[], None]]:
    """Run ``app`` on a background loop with its lifespan entered; return the WSGI callable and a stopper."""
    from a2wsgi import ASGIMiddleware

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="mediaguru-asgi", daemon=True)
    thread.start()
    ready = threading.Event()
    stop: dict[str, asyncio.Event] = {}

    async def hold() -> None:
        stop["event"] = asyncio.Event()
        async with app.router.lifespan_context(app):
            ready.set()
            await stop["event"].wait()

    future = asyncio.run_coroutine_threadsafe(hold(), loop)
    future.add_done_callback(lambda _: ready.set())  # also unblocks on startup failure

    def shutdown() -> None:
        if "event" in stop:
            loop.call_soon_threadsafe(stop["event"].set)
        try:
            future.result(timeout=STARTUP_TIMEOUT)
        except Exception:
            logger.warning("ASGI lifespan ended with an error")
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=STARTUP_TIMEOUT)

    if not ready.wait(STARTUP_TIMEOUT) or future.done():
        shutdown()
        raise ConfigError("the ASGI application failed to start")
    return ASGIMiddleware(app, loop=loop), shutdown
