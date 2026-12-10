"""MCP server (FastMCP). Install with ``pip install "mediaguru[mcp]"``.

Tools: ``publish_post``, ``delete_post``, ``status``, ``history``, ``preview_post``, ``draft_post``.
Streamable HTTP at ``/mcp`` (stateless, JSON responses) plus the ``/x/auth`` and ``/linkedin/auth`` OAuth
redirect routes. ``/docs`` (Swagger UI), ``/redoc`` and ``/openapi.json`` describe the endpoint and each tool's
arguments. Tools never raise for expected problems: they return ``{"ok": False, "error": ...}``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from mediaguru import __version__
from mediaguru.client import MediaGuru
from mediaguru.config import PLATFORMS, Settings
from mediaguru.errors import MediaGuruError, ValidationError
from mediaguru.server import routes

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"


def create_mcp(mg: MediaGuru | None = None, settings: Settings | None = None) -> FastMCP:
    """Build the FastMCP server with its tools and OAuth/health routes.

    Args:
        mg: Client to serve (default: built from ``settings``).
        settings: Settings (default ``mg.settings`` or :meth:`Settings.load`).

    Returns:
        The server (use :func:`create_mcp_app` for the HTTP app).
    """
    mg, settings = routes.resolve(mg, settings)
    mcp = FastMCP("mediaguru", instructions="Publish to X and LinkedIn. Authorize first at /x/auth and /linkedin/auth.")
    _add_tools(mcp, mg, settings.media_dir)
    _add_custom_routes(mcp, mg, settings)
    _add_docs_routes(mcp, secured=bool(settings.env.get(routes.API_KEY_ENV)))
    return mcp


def create_mcp_app(mg: MediaGuru | None = None, settings: Settings | None = None):
    """Build the ASGI app: MCP at ``/mcp`` (stateless, JSON) plus the auth routes.

    Args:
        mg: Client to serve.
        settings: Settings; ``MEDIAGURU_API_KEY`` in its environment turns on the bearer guard.

    Returns:
        A Starlette app whose lifespan must be running (``serve`` takes care of it).
    """
    mg, settings = routes.resolve(mg, settings)
    key = settings.env.get(routes.API_KEY_ENV)
    middleware = [Middleware(routes.HostOriginMiddleware, hosts=routes.allowed_hosts(settings))]
    if key:
        middleware.append(
            Middleware(
                routes.ApiKeyMiddleware,
                key=key,
                open_paths=frozenset({"/health", *routes.DOCS_PATHS, *routes.auth_paths(settings)}),
                auth_paths=routes.auth_paths(settings),
            )
        )
    return create_mcp(mg, settings).http_app(
        path=MCP_PATH, stateless_http=True, json_response=True, middleware=middleware
    )


def _guard(fn: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Decorator turning package errors into ``{"ok": False, "error": ...}`` results."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return await fn(*args, **kwargs)
        except MediaGuruError as exc:
            return {"ok": False, "error": str(exc)}

    return wrapper


def _local_file(image_path: str, media_dir: Path | None = None) -> Path:
    """Accept only an existing local file path (no URLs), inside ``media_dir`` when that is set.

    Args:
        image_path: Candidate path.
        media_dir: Allowed root (``server.media_dir``) or None for no confinement.

    Returns:
        The resolved path (symlinks followed, so escapes are caught).

    Raises:
        ValidationError: Looks like a URL or is not an existing file.
    """
    if "://" in image_path:
        raise ValidationError("image_path must be a local file, not a URL")
    path = Path(image_path).expanduser()
    if not path.is_file():
        raise ValidationError(f"image_path is not an existing file: {path.name}")
    resolved = path.resolve()
    if media_dir is not None and not resolved.is_relative_to(media_dir.expanduser().resolve()):
        raise ValidationError("image_path is outside the configured media_dir")
    return resolved


def _add_tools(mcp: FastMCP, mg: MediaGuru, media_dir: Path | None = None) -> None:
    """Register the tools on ``mcp``."""

    @mcp.tool
    @_guard
    async def publish_post(
        text: str,
        platforms: list[str] | None = None,
        image_path: str | None = None,
        alt: str | None = None,
        dry_run: bool = False,
        markdown: bool = True,
        generate_image: str | None = None,
    ) -> dict[str, Any]:
        """Publish text (optionally with one local image or video, or a generated image) to X and/or LinkedIn.

        Args:
            text: Post body (Markdown is converted per platform unless markdown is false).
            platforms: Subset of ["x", "linkedin"]; default all configured.
            image_path: Existing local image/video file.
            alt: Alt text for the media.
            dry_run: Validate only; nothing is sent.
            markdown: Convert Markdown per platform (default); false sends the text unchanged.
            generate_image: Prompt of an image to generate and attach (instead of image_path). Alt text defaults to it.
        """
        media = [_local_file(image_path, media_dir)] if image_path else []
        return await routes.publish(
            mg,
            text,
            platforms=platforms,
            media=media,
            alt=alt,
            dry_run=dry_run,
            markdown=markdown,
            generate_image=generate_image,
        )

    @mcp.tool
    @_guard
    async def delete_post(platform: str, post_id: str) -> dict[str, Any]:
        """Delete a post this account published.

        Args:
            platform: "x" or "linkedin".
            post_id: Id from the publish result.
        """
        return await routes.delete(mg, platform, post_id)

    @mcp.tool
    async def status() -> dict[str, Any]:
        """Show, per platform, whether credentials and authorization exist and which account is linked."""
        return await routes.status(mg)

    @mcp.tool
    def history(limit: int = 20) -> list[dict[str, Any]]:
        """List the most recent publish attempts, newest first.

        Args:
            limit: Maximum entries (1-200).
        """
        return routes.history(mg, limit)

    @mcp.tool
    @_guard
    async def draft_post(instruction: str, thread: bool = False) -> dict[str, Any]:
        """Draft LinkedIn and X posts (one per configured language) with the LLM. Publishes nothing.

        Args:
            instruction: What to write about, e.g. "create a post about market risk management".
            thread: True to draft the X post as a thread (each tweet in ``parts``) instead of a single post.
        """
        return await routes.draft(mg, instruction, thread)

    @mcp.tool
    def preview_post(text: str, platforms: list[str] | None = None) -> dict[str, Any]:
        """Format Markdown-ish text for each platform and report limit problems. Sends nothing.

        Args:
            text: Source text.
            platforms: Subset of ["x", "linkedin"]; default all configured.
        """
        try:
            return routes.preview(mg, text, platforms)
        except MediaGuruError as exc:
            return {"ok": False, "error": str(exc)}


def _add_custom_routes(mcp: FastMCP, mg: MediaGuru, settings: Settings) -> None:
    """Register ``/<platform>/auth`` and ``/health``."""

    def make(platform: str) -> Callable[[Request], Awaitable[Response]]:
        async def auth(request: Request) -> Response:
            reply = await routes.auth_endpoint(mg, platform, dict(request.query_params), dict(request.cookies))
            headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
            response: Response = (
                RedirectResponse(reply.location, status_code=reply.status, headers=headers)
                if reply.location
                else HTMLResponse(reply.html, status_code=reply.status, headers=headers)
            )
            if reply.cookie:
                response.set_cookie(*reply.cookie, max_age=routes.COOKIE_TTL, path="/", httponly=True, samesite="lax")
            return response

        return auth

    for platform in PLATFORMS:
        mcp.custom_route(f"/{platform}/auth", methods=["GET"], name=f"{platform}_auth")(make(platform))
    for path, platform in routes.auth_path_platforms(settings).items():  # forced <PLATFORM>_AUTHORIZED_REDIRECT_URL
        mcp.custom_route(path, methods=["GET"], name=f"{platform}_auth_forced")(make(platform))

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:  # ruff: ignore[unused-async]
        return JSONResponse({"ok": True, "version": __version__})


def _example_arguments(schema: dict[str, Any]) -> dict[str, Any]:
    """Sample ``arguments`` for a tool: the required properties plus any non-null defaults."""
    props: dict[str, Any] = schema.get("properties", {})
    placeholder = {"string": "string", "integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}
    sample: dict[str, Any] = {}
    for name, prop in props.items():
        if prop.get("default") is not None:
            sample[name] = prop["default"]
        elif name in schema.get("required", ()):
            sample[name] = placeholder.get(prop.get("type", "string"), "string")
    return sample


def openapi_document(tools: list[Any], *, secured: bool = False) -> dict[str, Any]:
    """OpenAPI description of the MCP endpoint: one JSON-RPC ``POST /mcp`` with a ``tools/call`` example per tool.

    Args:
        tools: The registered FastMCP tools (``name``, ``description``, ``parameters``).
        secured: Declare the bearer scheme (``MEDIAGURU_API_KEY`` is set).

    Returns:
        The OpenAPI 3.1 document.
    """

    def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

    examples: dict[str, Any] = {
        "tools/list": {"summary": "List the tools", "value": rpc("tools/list", {})},
    }
    schemas: dict[str, Any] = {}
    lines = []
    for tool in tools:
        schemas[f"{tool.name}_arguments"] = tool.parameters
        first = (tool.description or "").split("\n\n")[0].strip()
        lines.append(f"- `{tool.name}`: {first}")
        examples[tool.name] = {
            "summary": f"tools/call {tool.name}",
            "description": first,
            "value": rpc("tools/call", {"name": tool.name, "arguments": _example_arguments(tool.parameters)}),
        }
    spec: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": "mediaguru MCP",
            "version": __version__,
            "description": "Model Context Protocol server (streamable HTTP, stateless, JSON responses). "
            "Pick a request example below; the argument schema of each tool is under *Schemas*.\n\n" + "\n".join(lines),
        },
        "paths": {
            MCP_PATH: {
                "post": {
                    "summary": "MCP JSON-RPC endpoint",
                    "parameters": [
                        {
                            "name": "Accept",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string", "default": "application/json, text/event-stream"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}, "examples": examples}},
                    },
                    "responses": {"200": {"description": "JSON-RPC response"}},
                }
            },
            "/health": {"get": {"summary": "Liveness", "responses": {"200": {"description": "ok"}}}},
            "/{platform}/auth": {
                "get": {
                    "summary": "OAuth start/redirect for x or linkedin",
                    "parameters": [{"name": "platform", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "HTML or redirect"}},
                }
            },
        },
        "components": {"schemas": schemas},
    }
    return routes.secure_openapi(spec, open_paths=frozenset({"/health"})) if secured else spec


def _add_docs_routes(mcp: FastMCP, secured: bool = False) -> None:
    """Register ``/docs`` (Swagger UI), ``/redoc`` and ``/openapi.json`` describing the MCP tools."""

    @mcp.custom_route("/openapi.json", methods=["GET"])
    async def spec(_: Request) -> Response:
        return JSONResponse(openapi_document(list(await mcp.list_tools(run_middleware=False)), secured=secured))

    @mcp.custom_route("/docs", methods=["GET"])
    async def docs(_: Request) -> Response:  # ruff: ignore[unused-async]
        return HTMLResponse(routes.swagger_html("mediaguru MCP"))

    @mcp.custom_route("/redoc", methods=["GET"])
    async def redoc(_: Request) -> Response:  # ruff: ignore[unused-async]
        return HTMLResponse(routes.redoc_html("mediaguru MCP"))
