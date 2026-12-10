"""REST API (FastAPI). Install with ``pip install "mediaguru[api]"``; serve with ``mediaguru serve``.

Endpoints: ``GET /{platform}/auth``, ``GET /status``, ``POST /publish`` (multipart), ``POST /draft`` (JSON: LLM-drafted
posts, publishes nothing), ``DELETE /{platform}/posts/{id}``, ``GET /history``, ``GET /health``;
Swagger UI at ``/docs``, ReDoc at ``/redoc``, the schema at ``/openapi.json``.
Every route except the OAuth redirect, ``/health`` and those docs requires
``Authorization: Bearer $MEDIAGURU_API_KEY`` when that variable is set (mandatory off loopback, see ``serve``);
starting an OAuth flow also accepts ``?key=`` (browsers cannot set headers). Requests with a foreign ``Host`` or
``Origin`` are refused (403).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, BinaryIO

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import FormData, UploadFile

from mediaguru import __version__
from mediaguru.client import MediaGuru
from mediaguru.config import Settings
from mediaguru.errors import AuthError, ConfigError, MediaGuruError, ValidationError
from mediaguru.server import routes

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # per file; X allows up to 512 MB videos
MAX_FORM_BYTES = 4 * MAX_UPLOAD_BYTES  # whole request, checked from Content-Length
CHUNK = 1024 * 1024

_STATUS = {ConfigError: 400, ValidationError: 422, AuthError: 409}


def create_app(mg: MediaGuru | None = None, settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application.

    Args:
        mg: Client to serve (default: built from ``settings``).
        settings: Settings (default ``mg.settings`` or :meth:`Settings.load`).

    Returns:
        The ASGI app, with the API-key guard installed when ``MEDIAGURU_API_KEY`` is set.
    """
    mg, settings = routes.resolve(mg, settings)
    app = FastAPI(title="mediaguru", version=__version__)  # /docs, /redoc and /openapi.json
    _install_handlers(app)
    _add_routes(app, mg, settings)
    _document(app)
    app.add_middleware(
        routes.ApiKeyMiddleware,
        key=settings.env.get(routes.API_KEY_ENV),
        open_paths=frozenset({"/health", *routes.DOCS_PATHS, *routes.auth_paths(settings)}),
        auth_paths=routes.auth_paths(settings),
    )
    app.add_middleware(routes.HostOriginMiddleware, hosts=routes.allowed_hosts(settings))  # outermost
    return app


def _document(app: FastAPI) -> None:
    """Add the bearer scheme to the generated OpenAPI document (the *Authorize* button of ``/docs``)."""
    generate = app.openapi

    def openapi() -> dict[str, object]:
        if app.openapi_schema is None:
            routes.secure_openapi(generate(), open_paths=frozenset({"/health"}))
        return app.openapi_schema or {}

    app.openapi = openapi  # type: ignore[method-assign]


_PUBLISH_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string", "description": "Post body (Markdown unless markdown=false)."},
                        "platforms": {"type": "string", "description": 'Comma-separated subset, e.g. "x,linkedin".'},
                        "image": {"type": "string", "format": "binary", "description": "Image or video file."},
                        "video": {"type": "string", "format": "binary", "description": "Video file."},
                        "alt": {"type": "string", "description": "Alt text for the media."},
                        "visibility": {"type": "string", "description": "LinkedIn visibility."},
                        "dry_run": {"type": "boolean", "default": False, "description": "Validate only."},
                        "markdown": {"type": "boolean", "default": True, "description": "Convert Markdown."},
                        "generate_image": {"type": "string", "description": "Prompt of an image to generate."},
                    },
                }
            }
        },
    }
}
_DRAFT_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["instruction"],
                    "properties": {
                        "instruction": {"type": "string", "description": "What to write about."},
                        "thread": {"type": "boolean", "default": False, "description": "Draft the X post as a thread."},
                    },
                }
            }
        },
    }
}


def _install_handlers(app: FastAPI) -> None:
    """Map package errors to HTTP statuses and cap request size."""

    @app.exception_handler(MediaGuruError)
    def _on_error(_: Request, exc: MediaGuruError) -> JSONResponse:
        code = next((c for t, c in _STATUS.items() if isinstance(exc, t)), 400)
        return JSONResponse({"detail": str(exc)}, status_code=code)

    @app.middleware("http")
    async def _limit(request: Request, call_next):
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_FORM_BYTES:
            return JSONResponse({"detail": "request too large"}, status_code=413)
        return await call_next(request)


def _add_routes(app: FastAPI, mg: MediaGuru, settings: Settings) -> None:
    """Register the endpoints on ``app``."""

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "version": __version__}

    @app.get("/status")
    async def status() -> dict[str, dict[str, object]]:
        return await routes.status(mg)

    @app.get("/history")
    async def history(limit: Annotated[int, Query(ge=1, le=routes.HISTORY_MAX)] = 20) -> list[dict[str, object]]:
        return routes.history(mg, limit)

    @app.delete("/{platform}/posts/{post_id:path}")
    async def delete(platform: str, post_id: str) -> dict[str, object]:
        return await routes.delete(mg, platform, post_id)

    async def oauth(platform: str, request: Request) -> Response:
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

    @app.get("/{platform}/auth")
    async def auth(platform: str, request: Request) -> Response:
        return await oauth(platform, request)

    def forced(platform: str) -> Callable[[Request], Awaitable[Response]]:
        async def handler(request: Request) -> Response:
            return await oauth(platform, request)

        return handler

    # <PLATFORM>_AUTHORIZED_REDIRECT_URL with a path other than /<platform>/auth: serve that exact path too.
    for path, platform in routes.auth_path_platforms(settings).items():
        app.add_api_route(path, forced(platform), methods=["GET"], include_in_schema=False)

    @app.post("/publish", openapi_extra=_PUBLISH_BODY)
    async def publish(request: Request) -> dict[str, object]:
        # Parsed by hand: browsers send an empty string part for an unused file input, which typed
        # ``UploadFile`` parameters reject.
        async with request.form() as form:
            text = form.get("text")
            if not isinstance(text, str):
                raise ValidationError("form field 'text' is required")
            uploads = [
                u for u in [*form.getlist("image"), *form.getlist("video")] if isinstance(u, UploadFile) and u.filename
            ]
            tmp = Path(tempfile.mkdtemp(prefix="mediaguru-"))
            try:
                files = [await _save(u, tmp, i) for i, u in enumerate(uploads)]
                return await routes.publish(
                    mg,
                    text,
                    platforms=_field(form, "platforms"),
                    media=files,
                    alt=_field(form, "alt"),
                    visibility=_field(form, "visibility"),
                    dry_run=(_field(form, "dry_run") or "").lower() in TRUE,
                    markdown=(_field(form, "markdown") or "true").lower() in TRUE,
                    generate_image=_field(form, "generate_image"),
                )
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    @app.post("/draft", openapi_extra=_DRAFT_BODY)
    async def draft(request: Request) -> dict[str, object]:
        """Draft posts with the LLM (JSON ``{"instruction": "...", "thread": false}``); nothing is published."""
        try:
            body = await request.json()
        except ValueError as exc:
            raise ValidationError("body must be JSON") from exc
        if not isinstance(body, dict):
            raise ValidationError("body must be a JSON object")
        return await routes.draft(mg, body.get("instruction"), body.get("thread", False))


TRUE = frozenset({"1", "true", "yes", "on"})


def _field(form: FormData, name: str) -> str | None:
    """A text field of the form, or None when absent or a file."""
    value = form.get(name)
    return value if isinstance(value, str) else None


async def _save(upload: UploadFile, directory: Path, index: int) -> Path:
    """Store an upload under a server-chosen name (only the suffix of the client's name is kept).

    Args:
        upload: Multipart file.
        directory: Private temp directory.
        index: Position, used to build a unique name.

    Returns:
        The saved path.

    Raises:
        HTTPException: 413 when the file exceeds ``MAX_UPLOAD_BYTES``.
    """
    suffix = Path(upload.filename or "").suffix.lower()[:10]
    dest = directory / f"upload{index}{suffix}"
    if not await asyncio.to_thread(_copy_limited, upload.file, dest, MAX_UPLOAD_BYTES):
        raise HTTPException(status_code=413, detail="upload too large")
    return dest


def _copy_limited(src: BinaryIO, dest: Path, limit: int) -> bool:
    """Copy ``src`` to ``dest`` in chunks; False (and nothing kept) when it exceeds ``limit`` bytes."""
    size = 0
    with dest.open("wb") as out:
        while chunk := src.read(CHUNK):
            size += len(chunk)
            if size > limit:
                return False
            out.write(chunk)
    return True
