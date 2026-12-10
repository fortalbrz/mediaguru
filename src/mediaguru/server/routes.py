"""Framework-neutral handlers shared by the REST API and the MCP server.

Nothing in this module imports FastAPI, FastMCP or Starlette. Handlers raise ``MediaGuruError`` subclasses for
problems found before publishing starts (the callers map them to HTTP codes or tool errors); nothing returned
here ever contains a token or client secret.
"""

from __future__ import annotations

import hmac
import html
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mediaguru.client import MediaGuru
from mediaguru.config import PLATFORMS, Settings
from mediaguru.errors import MediaGuruError, ValidationError
from mediaguru.models import Post, PostResult, Report, Visibility

API_KEY_ENV = "MEDIAGURU_API_KEY"
HISTORY_MAX = 200
MAX_MESSAGE = 200  # characters of an untrusted error message shown on the auth page

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def resolve(mg: MediaGuru | None, settings: Settings | None) -> tuple[MediaGuru, Settings]:
    """Pick the client and settings a server should use.

    Args:
        mg: Existing client, or None to build one.
        settings: Settings, or None to take ``mg.settings`` / :meth:`Settings.load`.

    Returns:
        The client and the settings in effect.
    """
    if mg is not None:
        return mg, settings or mg.settings
    settings = settings or Settings.load()
    return MediaGuru(settings), settings


def check_platform(name: str) -> str:
    """Validate a platform name.

    Args:
        name: Candidate (case-insensitive).

    Returns:
        The normalised name.

    Raises:
        ValidationError: Not ``"x"`` or ``"linkedin"``.
    """
    clean = name.strip().lower()
    if clean not in PLATFORMS:
        raise ValidationError(f"unknown platform {name[:40]!r}; expected one of {PLATFORMS}")
    return clean


def parse_platforms(value: str | Sequence[str] | None) -> tuple[str, ...] | None:
    """Turn ``"x,linkedin"`` (or a list) into validated names.

    Args:
        value: Comma separated string, sequence or None/empty for the configured defaults.

    Returns:
        Validated names, or None to use ``settings.platforms``.
    """
    parts = value.split(",") if isinstance(value, str) else list(value or ())
    names = [check_platform(p) for p in parts if p.strip()]
    return tuple(dict.fromkeys(names)) or None


def parse_visibility(value: str | None) -> Visibility:
    """Validate a visibility string.

    Args:
        value: ``PUBLIC`` / ``CONNECTIONS`` (any case) or None.

    Returns:
        The enum member.

    Raises:
        ValidationError: Unknown value.
    """
    try:
        return Visibility((value or "PUBLIC").strip().upper())
    except ValueError:
        raise ValidationError("visibility must be PUBLIC or CONNECTIONS") from None


# ---------------------------------------------------------------------- OAuth


@dataclass(frozen=True, slots=True)
class AuthReply:
    """What an ``/<platform>/auth`` request should answer (framework neutral).

    Attributes:
        status: HTTP status.
        location: Redirect target (status 302) or None.
        html: Page body (empty for redirects).
        cookie: ``(name, value)`` binding the flow to the browser that started it (set on the redirect).
    """

    status: int
    location: str | None = None
    html: str = ""
    cookie: tuple[str, str] | None = None


COOKIE_TTL = 600  # seconds; same as the pending-state TTL in MediaGuru


def cookie_name(platform: str) -> str:
    """Name of the cookie that binds an OAuth flow to its initiating browser.

    Args:
        platform: ``"x"`` or ``"linkedin"``.

    Returns:
        The cookie name.
    """
    return f"mediaguru_{platform}_state"


def auth_page(*, ok: bool, message: str) -> str:
    """Render the small result page; ``message`` is escaped, so untrusted text is safe.

    Args:
        ok: Success or failure styling.
        message: Text to show (may contain untrusted query data).

    Returns:
        A complete HTML document.
    """
    title = "Authorized" if ok else "Authorization failed"
    body = html.escape(message[:MAX_MESSAGE])
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="referrer" content="no-referrer">'
        f"<title>mediaguru: {title}</title></head>"
        '<body style="font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto">'
        f"<h1>{title}</h1><p>{body}</p><p>You can close this tab.</p></body></html>"
    )


def auth_start(mg: MediaGuru, platform: str) -> str:
    """Begin an OAuth flow.

    Args:
        mg: Client.
        platform: ``"x"`` or ``"linkedin"``.

    Returns:
        The authorization URL to redirect the browser to.
    """
    return mg.begin_auth(check_platform(platform)).url


async def auth_finish(mg: MediaGuru, platform: str, code: str, state: str) -> tuple[bool, str]:
    """Complete an OAuth flow; never raises for expected failures.

    Args:
        mg: Client.
        platform: ``"x"`` or ``"linkedin"``.
        code: Authorization code from the redirect.
        state: State from the redirect.

    Returns:
        ``(ok, message)`` with a secret-free message.
    """
    try:
        await mg.acomplete_auth(check_platform(platform), code, state)
    except MediaGuruError as exc:
        return False, str(exc)
    return True, f"{platform} is now authorized."


async def auth_endpoint(
    mg: MediaGuru,
    platform: str,
    query: Mapping[str, str],
    cookies: Mapping[str, str] | None = None,
) -> AuthReply:
    """Handle ``GET /<platform>/auth``: redirect when there is no ``code``, otherwise complete the flow.

    The state is bound to the browser that started the flow by a cookie, so a code planted by a third party
    (login CSRF) is rejected.

    Args:
        mg: Client.
        platform: Path segment.
        query: Query parameters of the request.
        cookies: Request cookies.

    Returns:
        The reply (302, 200 or 400).
    """
    try:
        return await _auth_dispatch(mg, check_platform(platform), query, cookies or {})
    except MediaGuruError as exc:
        return _failed(str(exc))


async def _auth_dispatch(
    mg: MediaGuru,
    name: str,
    query: Mapping[str, str],
    cookies: Mapping[str, str],
) -> AuthReply:
    """Decide between error page, redirect and completion for a validated platform."""
    if query.get("error"):
        return _failed(f"{name} reported an error: {query.get('error_description') or query['error']}")
    code, state = query.get("code"), query.get("state")
    if not code and not state:
        req = mg.begin_auth(name)
        return AuthReply(302, location=req.url, cookie=(cookie_name(name), req.state))
    if not code or not state:
        return _failed("the redirect is missing 'code' or 'state'")
    if not hmac.compare_digest(cookies.get(cookie_name(name), ""), state):
        return _failed(
            "this authorization was not started from this browser; start the authorization again from the beginning"
        )
    ok, message = await auth_finish(mg, name, code, state)
    return AuthReply(200 if ok else 400, html=auth_page(ok=ok, message=message))


def _failed(message: str) -> AuthReply:
    """A 400 reply with an escaped message."""
    return AuthReply(400, html=auth_page(ok=False, message=message))


# ---------------------------------------------------------------------- operations


async def publish(
    mg: MediaGuru,
    text: str,
    *,
    platforms: str | Sequence[str] | None = None,
    media: Sequence[str | Path] = (),
    alt: str | None = None,
    visibility: str | None = None,
    dry_run: bool = False,
    markdown: bool = True,
    generate_image: str | None = None,
) -> dict[str, object]:
    """Publish (or dry-run) a post.

    Mirrors ``mediaguru post``: with ``markdown`` the text is converted per platform, platforms that end up with
    the same text are published together, and every group is validated before anything is sent.

    Args:
        mg: Client.
        text: Post body.
        platforms: Comma separated names or a list; default the configured platforms.
        media: Local files to attach.
        alt: Alt text for media.
        visibility: ``PUBLIC`` or ``CONNECTIONS``.
        dry_run: Validate only.
        markdown: Convert Markdown per platform (``False`` sends ``text`` unchanged).
        generate_image: Prompt for an image to generate with ``pyllmrouter`` and attach (not with ``media``; a dry
            run does not generate).

    Returns:
        ``Report.to_dict()``, plus ``"generated_image": {"path", "provider", "model"}`` when one was generated.

    Raises:
        ValidationError: Both ``media`` and ``generate_image`` were given, or a group fails validation.
        ConfigError: Image generation is not available (nothing is published).
    """  # ruff: ignore[docstring-extraneous-exception]
    if generate_image and media:
        raise ValidationError("give either a media file or generate_image, not both")
    generated = None
    if generate_image and not dry_run:
        from mediaguru import images

        generated = await images.agenerate_image(mg.settings, generate_image)
        media, alt = [generated.path], alt or images.alt_for(generated.prompt)
    names = parse_platforms(platforms) or mg.settings.platforms
    groups = _group_by_text(names, text, markdown=markdown)
    kwargs: dict[str, Any] = {
        "media": list(media) or None,
        "alt": alt or None,
        "visibility": parse_visibility(visibility),
    }
    for txt, group in groups.items():  # preflight: nothing is sent unless every group validates
        await mg.apost(txt, to=group, dry_run=True, **kwargs)
    results: dict[str, PostResult] = {}
    for txt, group in groups.items():
        report = await mg.apost(txt, to=group, dry_run=dry_run, **kwargs)
        results.update({r.platform: r for r in report.results})
    out = Report(tuple(results[n] for n in names if n in results)).to_dict()
    if generated:
        out["generated_image"] = {"path": str(generated.path), "provider": generated.provider, "model": generated.model}
    return out


def _group_by_text(names: Sequence[str], text: str, *, markdown: bool) -> dict[str, list[str]]:
    """Group platforms that receive the same final text."""
    from mediaguru.markup import format_text

    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(format_text(text, platform=n) if markdown else text, []).append(n)
    return groups


async def delete(mg: MediaGuru, platform: str, post_id: str) -> dict[str, object]:
    """Delete a post.

    Args:
        mg: Client.
        platform: ``"x"`` or ``"linkedin"``.
        post_id: Platform post id.

    Returns:
        ``PostResult.to_dict()``.
    """
    return (await mg.adelete(check_platform(platform), post_id)).to_dict()


async def status(mg: MediaGuru) -> dict[str, dict[str, object]]:
    """Per-platform credential/authorization state (no tokens).

    Args:
        mg: Client.

    Returns:
        ``MediaGuru.astatus()``.
    """
    return await mg.astatus()


def history(mg: MediaGuru, limit: int = 20) -> list[dict[str, object]]:
    """Newest publish log entries.

    Args:
        mg: Client.
        limit: Maximum entries (clamped to 1..200).

    Returns:
        Entries, newest first.
    """
    return mg.history.recent(max(1, min(limit, HISTORY_MAX)))


def preview(mg: MediaGuru, text: str, platforms: str | Sequence[str] | None = None) -> dict[str, object]:
    """Format and validate a post per platform without sending anything.

    Args:
        mg: Client.
        text: Markdown-ish source text.
        platforms: Names (default the configured platforms).

    Returns:
        ``{"ok": bool, "platforms": {name: {"text", "length", "problems", "ok"}}}``.
    """
    from mediaguru.markup import format_text
    from mediaguru.platforms.x import x_weighted_length

    out: dict[str, dict[str, object]] = {}
    for name in parse_platforms(platforms) or mg.settings.platforms:
        formatted = format_text(text, platform=name)
        problems = mg.platform(name).validate(Post(text=formatted))
        out[name] = {
            "text": formatted,
            "length": x_weighted_length(formatted) if name == "x" else len(formatted),
            "problems": problems,
            "ok": not problems,
        }
    return {"ok": all(v["ok"] for v in out.values()), "platforms": out}


async def draft(mg: MediaGuru, instruction: object, thread: object = False) -> dict[str, object]:
    """Draft one post per platform and language with the LLM. Nothing is published.

    Args:
        mg: Client (its settings select platforms, languages, tier and LLM).
        instruction: What to write about.
        thread: Draft the X post as a thread (``[llm] x_thread_prompt``); its ``parts`` hold the tweets.

    Returns:
        ``{"ok": True, "posts": [{"platform", "language", "text", "length", "limit", "ok", "problems"}, ...]}``,
        plus ``"image_prompt"`` when ``[llm] image`` is on and the model wrote one.

    Raises:
        ValidationError: Not a non-empty string, a malformed model reply, or a post over its limit.
        ConfigError: ``pyllmrouter`` is missing or no provider is usable.
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru.drafting import DraftSession, ensure_valid

    if not isinstance(instruction, str):
        raise ValidationError("'instruction' must be a string")
    if not isinstance(thread, bool):
        raise ValidationError("'thread' must be true or false")
    session = DraftSession(mg.settings)
    drafts = ensure_valid(await session.adraft(instruction, thread=thread))
    out: dict[str, object] = {"ok": True, "posts": [d.to_dict() for d in drafts]}
    if session.image_prompt:
        out["image_prompt"] = session.image_prompt
    return out


# ---------------------------------------------------------------------- guards

AUTH_PATHS = frozenset(f"/{p}/auth" for p in PLATFORMS)
OPEN_PATHS = frozenset({"/health", *AUTH_PATHS})  # default paths; apps use ``{"/health", *auth_paths(settings)}``
"""Paths reachable without the API key, except that an OAuth *start* (no code/state/error) needs it."""

_CALLBACK_PARAMS = frozenset({"code", "state", "error"})
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


async def _send_json(send: Send, status: int, detail: str, extra: Sequence[tuple[bytes, bytes]] = ()) -> None:
    """Answer with a small JSON error."""
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class ApiKeyMiddleware:
    """Pure ASGI bearer-token guard (constant-time compare) shared by the API and the MCP app.

    ``/health`` and the OAuth *callback* (``/<platform>/auth`` with ``code``/``state``/``error``) stay open: the
    provider's redirect cannot carry a header, and the callback is bound to the starting browser by a cookie. The
    OAuth *start* (no such parameters) needs the key, as ``Authorization: Bearer`` or a ``key`` query parameter
    (a browser cannot set headers; tradeoff: the key may then appear in browser history and access logs, so use a
    key meant for this purpose).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        key: str | None,
        open_paths: frozenset[str] = frozenset(),
        auth_paths: frozenset[str] = AUTH_PATHS,
    ) -> None:
        """Wrap ``app``.

        Args:
            app: The ASGI application.
            key: Expected bearer token; None or empty disables the guard (loopback only, see ``serve``).
            open_paths: Paths reachable without a token (OAuth redirect, health).
            auth_paths: The OAuth redirect paths (an OAuth *start* on them needs the key); see :func:`auth_paths`.
        """
        self.app = app
        self.key = (key or "").encode()
        self.open_paths = open_paths
        self.auth_paths = auth_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI entry point."""
        if scope["type"] != "http" or not self.key or self._is_open(scope) or self._authorized(scope):
            await self.app(scope, receive, send)
            return
        await _send_json(
            send,
            401,
            "missing or invalid bearer token (starting an OAuth flow also accepts ?key=<token>)",
            [(b"www-authenticate", b"Bearer")],
        )

    def _is_open(self, scope: Scope) -> bool:
        """Open path, except an OAuth start."""
        path = scope["path"]
        return path in self.open_paths and not (path in self.auth_paths and self._is_flow_start(scope))

    @staticmethod
    def _query(scope: Scope) -> dict[str, list[str]]:
        """Parsed query string of the request."""
        return parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)

    def _is_flow_start(self, scope: Scope) -> bool:
        """True when the request carries none of ``code``/``state``/``error``."""
        return not _CALLBACK_PARAMS & self._query(scope).keys()

    def _authorized(self, scope: Scope) -> bool:
        """True when the bearer header (or, for an OAuth start, ``?key=``) carries the right token."""
        for name, value in scope.get("headers", ()):
            if name.lower() == b"authorization":
                scheme, _, token = value.partition(b" ")
                return scheme.lower() == b"bearer" and hmac.compare_digest(token.strip(), self.key)
        if scope["path"] in self.auth_paths and self._is_flow_start(scope):
            return any(hmac.compare_digest(k.encode(), self.key) for k in self._query(scope).get("key", ()))
        return False


def auth_paths(settings: Settings) -> frozenset[str]:
    """Every path that serves the OAuth redirect: ``/<platform>/auth`` plus the path of a forced redirect URL.

    Args:
        settings: Settings (``<PLATFORM>_AUTHORIZED_REDIRECT_URL`` may add a path).

    Returns:
        The paths.
    """
    return frozenset({*AUTH_PATHS, *(urlsplit(settings.redirect_uri(p)).path or "/" for p in PLATFORMS)})


def auth_path_platforms(settings: Settings) -> dict[str, str]:
    """Map each non-default OAuth redirect path to its platform (empty without forced redirect URLs).

    Args:
        settings: Settings.

    Returns:
        ``{"/oauth/x": "x", ...}``.
    """
    return {path: p for p in PLATFORMS if (path := urlsplit(settings.redirect_uri(p)).path or "/") != f"/{p}/auth"}


def _hostname(authority: str) -> str:
    """Lower-case host of ``host[:port]`` (IPv6 brackets removed)."""
    try:
        return (urlsplit(f"//{authority}").hostname or "").lower()
    except ValueError:
        return ""


def allowed_hosts(settings: Settings) -> frozenset[str]:
    """Host names a request may be addressed to (defeats DNS rebinding).

    Args:
        settings: Settings; ``host`` and the host of ``public_url`` are added to the loopback names.

    Returns:
        Lower-case host names without port.
    """
    forced = {(urlsplit(settings.redirect_uri(p)).hostname or "").lower() for p in PLATFORMS}
    extra = {_hostname(settings.host), (urlsplit(settings.public_url).hostname or "").lower(), *forced}
    return LOOPBACK_HOSTS | {h for h in extra if h}


class HostOriginMiddleware:
    """Pure ASGI guard: ``Host`` must be allow-listed and a present ``Origin`` must match ``Host``.

    Stops DNS rebinding (foreign ``Host``) and cross-site form posts (foreign ``Origin``). ``/health`` is exempt
    from the Origin check only.
    """

    def __init__(self, app: ASGIApp, *, hosts: frozenset[str]) -> None:
        """Wrap ``app``.

        Args:
            app: The ASGI application.
            hosts: Allowed host names (see :func:`allowed_hosts`).
        """
        self.app = app
        self.hosts = hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI entry point."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", ())}
        host = headers.get(b"host", b"").decode("latin-1")
        if _hostname(host) not in self.hosts:
            await _send_json(send, 403, "host not allowed")
            return
        origin = headers.get(b"origin")
        if (
            origin is not None
            and scope["path"] != "/health"
            and urlsplit(origin.decode("latin-1")).netloc.lower() != host.lower()
        ):
            await _send_json(send, 403, "cross-origin request refused")
            return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------- API docs (Swagger UI / ReDoc)

DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})  # reachable without the key; the calls they make are not
_CDN = "https://cdn.jsdelivr.net/npm"


def secure_openapi(spec: dict[str, Any], *, open_paths: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Declare the bearer scheme in an OpenAPI document so the docs page offers an *Authorize* button.

    Args:
        spec: The OpenAPI document (modified in place).
        open_paths: Paths that need no token (their operations get an empty security requirement).

    Returns:
        ``spec``.
    """
    spec.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "description": f"The value of {API_KEY_ENV} (only needed when the server has it set).",
    }
    spec["security"] = [{"bearerAuth": []}]
    for path in open_paths & spec.get("paths", {}).keys():
        for operation in spec["paths"][path].values():
            operation["security"] = []
    return spec


def swagger_html(title: str, spec_url: str = "/openapi.json") -> str:
    """Swagger UI page (assets from a CDN) for the OpenAPI document at ``spec_url``."""
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{title} - Swagger UI</title>'
        f'<link rel="stylesheet" href="{_CDN}/swagger-ui-dist@5/swagger-ui.css"></head><body>'
        f'<div id="ui"></div><script src="{_CDN}/swagger-ui-dist@5/swagger-ui-bundle.js"></script>'
        f'<script>SwaggerUIBundle({{url:"{spec_url}",dom_id:"#ui"}})</script></body></html>'
    )


def redoc_html(title: str, spec_url: str = "/openapi.json") -> str:
    """ReDoc page (assets from a CDN) for the OpenAPI document at ``spec_url``."""
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{title} - ReDoc</title></head><body>'
        f'<redoc spec-url="{spec_url}"></redoc><script src="{_CDN}/redoc@2/bundles/redoc.standalone.js"></script>'
        "</body></html>"
    )
