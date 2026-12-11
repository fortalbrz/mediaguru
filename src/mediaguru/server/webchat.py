"""Web chat (``mediaguru serve app``): the ``mediaguru chat`` use case in a browser.

Install with ``pip install "mediaguru[app]"``. One page (``GET /``), a small JSON API under ``/api`` and the generated
images under ``/image/{session}/{n}``. The conversation is the CLI's: free text drafts posts with a
:class:`~mediaguru.drafting.DraftSession`; ``/post``, ``/dry``, ``/arxiv``, ``/resume``, ``/common_topic``,
``/scheduler``, ``/thread`` and ``/image`` work the same, except that a real publication is always a two-step
action: the command prepares what would go out and ``/post`` (or the "Publish" button) sends it.

Safety: LLM text is rendered with markdown-it with raw HTML **disabled** (it is escaped) and its link validator on
(``javascript:`` and similar are refused); images are served only from the files this session produced or attached.
Requests with a foreign ``Host``/``Origin`` are refused, and ``MEDIAGURU_API_KEY`` (mandatory off loopback) is
required as a bearer header or, for the browser, once as ``/?key=`` which stores an HttpOnly cookie.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML

from mediaguru import __version__
from mediaguru.client import MediaGuru
from mediaguru.config import LINKEDIN_LIMIT, PLATFORMS, Settings
from mediaguru.drafting import Draft, DraftSession, TalkSession
from mediaguru.errors import MediaGuruError
from mediaguru.images import IMAGE_RULES
from mediaguru.models import PostResult
from mediaguru.pipelines.publishing import PostImage, try_make_image
from mediaguru.server import routes
from mediaguru.server.webpage import PAGE

logger = logging.getLogger(__name__)

MAX_SESSIONS = 50
MAX_MESSAGE_CHARS = 20_000
MAX_DAYS = 31
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
COOKIE = "mediaguru_key"
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
HELP = (
    ("/write SUBJECT", "write the posts about SUBJECT; again to revise them (`/write make it shorter`)"),
    ("/post [x|linkedin] [lang ...]", "publish what was drafted (or prepared by a pipeline)"),
    ("/dry [x|linkedin] [lang ...]", "validate against the platforms, send nothing"),
    ("/arxiv [dry] [LINK]", "summarize a paper (arXiv/PDF/Google Drive LINK, else one it finds), then /post"),
    ("/resume [dry] URI", "read a page, PDF or X post, summarize it with the original link, then /post"),
    (
        "/common_topic [dry] [trend]",
        "write about one of the configured common_topics (trend: what is trending on it, web search), then /post",
    ),
    (
        "/scheduler [dry] DAYS",
        "draft and save now what the scheduler setting lists for DAYS days; run_scheduler posts it",
    ),
    ("/thread [on|off]", "draft the X post as a thread"),
    ("/image PATH | gen [prompt] | off", "attach a file or a generated image to every post"),
    ("/help", "show this help"),
)


class _Renderer(RendererHTML):
    """HTML renderer whose links open in a new tab without leaking the opener."""

    def link_open(self, tokens: Any, idx: int, options: Any, env: Any) -> str:  # noqa: PLR6301
        """Render ``<a>`` with ``target``/``rel`` attributes."""
        tokens[idx].attrSet("target", "_blank")
        tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
        return str(super().renderToken(tokens, idx, options, env))


def markdown() -> MarkdownIt:
    """Markdown renderer for untrusted text: tables and strikethrough on, raw HTML escaped, links validated."""
    return MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": False}, renderer_cls=_Renderer).enable(
        ["table", "strikethrough"]
    )


_MD = markdown()


def render(text: str) -> str:
    """Safe HTML for ``text`` (markdown)."""
    return _MD.render(text)


def draft_view(d: Draft) -> dict[str, Any]:
    """JSON for one draft: the raw text (to copy) and its safe HTML (per tweet for a thread)."""
    data = d.to_dict()
    data["html"] = render(d.text)
    data["parts_html"] = [render(p) for p in d.parts]
    return data


@dataclass(slots=True)
class Pending:
    """A prepared action that waits for ``/post``: what it will do and how to run it."""

    label: str
    run: Callable[[bool], Awaitable[None]]  # argument: dry_run


@dataclass(slots=True)
class Session:
    """One browser conversation."""

    id: str
    drafts_session: DraftSession
    talk_session: TalkSession
    messages: list[dict[str, Any]] = field(default_factory=list)
    drafts: list[Draft] = field(default_factory=list)
    pending: Pending | None = None
    image: Path | None = None
    alt: str | None = None
    images: list[Path] = field(default_factory=list)
    thread: bool = False
    last: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    background: set[asyncio.Task[None]] = field(default_factory=set)

    def say(self, role: str, text: str = "", **extra: Any) -> None:
        """Append a message (``role``: user, assistant, system, error); ``text`` is rendered as markdown."""
        self.messages.append({"id": len(self.messages), "role": role, "text": text, "html": render(text), **extra})

    def add_image(self, path: Path) -> str:
        """Register ``path`` for serving; returns its URL."""
        if path not in self.images:
            self.images.append(path)
        return f"/image/{self.id}/{self.images.index(path)}"


def select(drafts: list[Draft], tokens: list[str]) -> list[Draft]:
    """Drafts matching platform names and/or language tags (case-insensitive); none = all."""
    wanted = {t.lower() for t in tokens}
    platforms = wanted & set(PLATFORMS)
    languages = wanted - platforms
    return [
        d
        for d in drafts
        if (not platforms or d.platform in platforms) and (not languages or (d.language or "").lower() in languages)
    ]


class Chat:
    """The command interpreter shared by all sessions of one server."""

    def __init__(self, mg: MediaGuru) -> None:
        """Bind to the client that publishes."""
        self.mg = mg
        self.sessions: OrderedDict[str, Session] = OrderedDict()

    def session(self, sid: str) -> Session:
        """The session ``sid`` (created on first use; the oldest is dropped past :data:`MAX_SESSIONS`)."""
        if sid in self.sessions:
            self.sessions.move_to_end(sid)
            return self.sessions[sid]
        s = Session(sid, DraftSession(self.mg.settings), TalkSession(self.mg.settings))
        self.sessions[sid] = s
        while len(self.sessions) > MAX_SESSIONS:
            _, old = self.sessions.popitem(last=False)
            for task in old.background:
                task.cancel()
        return s

    # -------------------------------------------------------------- dispatch

    async def handle(self, s: Session, line: str) -> None:
        """Run one user line (a command or text for the LLM); results are appended to the session's messages."""
        line = line.strip()[:MAX_MESSAGE_CHARS]
        if not line:
            return
        head, _, rest = line.partition(" ")
        if head.startswith("\\") and head[1:].lower() in {c.split()[0][1:] for c, _ in HELP}:
            line = f"/{head[1:]} {rest}".strip()
        s.say("user", line, raw=True)
        try:
            async with s.lock:
                if line.startswith("/"):
                    await self.command(s, line)
                else:
                    await self.talk(s, line)
        except MediaGuruError as exc:
            s.say("error", str(exc))
        except Exception:
            logger.exception("web chat failure")
            s.say("error", "unexpected error (see the server log)")

    async def command(self, s: Session, line: str) -> None:
        """Dispatch ``/command args``."""
        cmd, *tokens = line.split()
        cmd = cmd.lower()
        handlers: dict[str, Callable[[Session, list[str]], Awaitable[None]]] = {
            "/help": self.help,
            "/write": lambda se, _: self.write(se, line.partition(" ")[2].strip()),
            "/post": lambda se, t: self.post(se, t, dry_run=False),
            "/dry": lambda se, t: self.post(se, t, dry_run=True),
            "/arxiv": self.arxiv,
            "/resume": self.resume,
            "/common_topic": self.common_topic,
            "/scheduler": self.scheduler,
            "/thread": self.thread,
            "/stop": self.stop,
            "/image": lambda se, _: self.image(se, line.partition(" ")[2].strip()),
        }
        handler = handlers.get(cmd)
        if handler is None:
            s.say("error", f"unknown command `{cmd}` (try /help)")
        else:
            await handler(s, tokens)

    async def help(self, s: Session, _: list[str]) -> None:
        """``/help``."""
        s.say("assistant", "| Command | What it does |\n|---|---|\n" + "\n".join(f"| `{c}` | {w} |" for c, w in HELP))

    # -------------------------------------------------------------- drafting

    async def talk(self, s: Session, line: str) -> None:
        """Free text: plain conversation with the LLM (nothing is drafted or published)."""
        s.say("assistant", await s.talk_session.atalk(line))

    async def write(self, s: Session, line: str) -> None:
        """``/write SUBJECT``: the LLM drafts (or revises) the posts."""
        if not line:
            s.say("error", "usage: `/write SUBJECT`")
            return
        s.drafts = await s.drafts_session.adraft(line, thread=s.thread)
        s.pending = None
        s.last = line
        s.say("assistant", "Here are the drafts. Ask for changes, or `/dry` to validate and `/post` to publish.")
        s.messages[-1]["drafts"] = [draft_view(d) for d in s.drafts]
        settings = self.mg.settings
        prompt = s.drafts_session.image_prompt
        if settings.create_image and prompt:
            try:
                await self.make_image(s, prompt)
            except MediaGuruError as exc:
                s.say("system", f"no image: {exc}")

    async def make_image(self, s: Session, prompt: str) -> None:
        """Generate an image and show it."""
        from mediaguru import images  # noqa: PLC0415

        got = await images.agenerate_image(self.mg.settings, prompt)
        s.image, s.alt = got.path, images.alt_for(prompt)
        s.say("assistant", f"Generated image ({got.provider}/{got.model}).", image=s.add_image(got.path))

    async def _auto_image(self, s: Session, drafts: list[Draft], *, dry_run: bool) -> PostImage | None:
        """The pipeline posts' image when ``[llm] image`` is on (never on a dry run); None when it cannot be made."""
        if dry_run or not self.mg.settings.create_image:
            return None
        got = await try_make_image(self.mg.settings, drafts)
        if got:
            s.say("assistant", "Generated image.", image=s.add_image(got.path))
        else:
            s.say("system", "no image: the posts go out without it")
        return got

    async def image(self, s: Session, arg: str) -> None:
        """``/image`` (status), ``off``, ``gen [prompt]`` or a file path."""
        word, _, rest = arg.partition(" ")
        if not arg:
            s.say(
                "assistant", f"image: `{s.image}`" if s.image else "image: none (`/image PATH`, `/image gen [prompt]`)"
            )
        elif word == "off" and not rest:
            s.image = s.alt = None
            s.say("assistant", "image removed")
        elif word == "gen":
            prompt = (
                rest.strip()
                or s.drafts_session.image_prompt
                or f"An illustration for a social media post about: {s.last}. {IMAGE_RULES}"
            )
            await self.make_image(s, prompt)
        else:
            path = await asyncio.to_thread(lambda: Path(arg.strip('"')).expanduser())
            if not await asyncio.to_thread(path.is_file):
                s.say("error", f"not a file: `{path}`")
                return
            s.image, s.alt = path, None
            if path.suffix.lower() in IMAGE_SUFFIXES:
                s.say("assistant", f"image: `{path}`", image=s.add_image(path))
            else:
                s.say("assistant", f"attached: `{path}`")

    async def stop(self, s: Session, _: list[str]) -> None:
        """``/stop``: cancel the running scheduler and forget the pending action."""
        for task in list(s.background):
            task.cancel()
        s.pending = None
        s.say("assistant", "stopped")

    async def thread(self, s: Session, tokens: list[str]) -> None:
        """``/thread [on|off]``."""
        arg = tokens[0].lower() if tokens else ""
        s.thread = arg == "on" if arg in {"on", "off"} else not s.thread
        s.say("assistant", f"X drafts are now {'a thread' if s.thread else 'a single post'}")

    # -------------------------------------------------------------- publishing

    def results_message(
        self, s: Session, rows: list[tuple[Draft, list[PostResult]]], *, warning: str | None = None
    ) -> bool:
        """Show per-platform results; True when all succeeded."""
        ok = True
        lines = []
        for d, answers in rows:
            for r in answers:
                ok = ok and r.ok
                detail = "dry-run" if r.dry_run else r.url or r.error or ""
                lines.append(f"- {'✅' if r.ok else '❌'} **{r.platform}** {d.language or ''} {detail}")
        if not lines:
            lines.append("nothing sent")
        if warning:
            lines.append(f"\n⚠️ {warning}")
        s.say("assistant" if ok else "error", "\n".join(lines), results=True)
        return ok

    async def post(self, s: Session, tokens: list[str], *, dry_run: bool) -> None:
        """``/post`` and ``/dry``: run the pending pipeline action, else publish the chosen drafts."""
        if s.pending is not None:
            pending = s.pending
            if dry_run:
                await pending.run(True)
                return
            s.pending = None
            await pending.run(False)
            return
        if not s.drafts:
            s.say("system", "nothing drafted yet: describe the post first")
            return
        chosen = select(s.drafts, tokens)
        if not chosen:
            s.say("system", "no draft matches " + " ".join(tokens))
            return
        if blocked := [d for d in chosen if not d.ok]:
            problems = "\n".join(f"- {d.platform} {d.language or ''}: {'; '.join(d.problems)}" for d in blocked)
            s.say("error", f"nothing sent: ask the LLM to shorten those posts first\n{problems}")
            return
        rows: list[tuple[Draft, list[PostResult]]] = []
        for d in chosen:
            extra: dict[str, Any] = {"alt": s.alt} if s.image and s.alt else {}
            if d.thread:
                reports = await self.mg.apost_thread(d.parts, dry_run=dry_run)
                rows.append((d, [r for rep in reports for r in rep.results]))
            else:
                report = await self.mg.apost(
                    d.text, [s.image] if s.image else None, to=[d.platform], dry_run=dry_run, **extra
                )
                rows.append((d, list(report.results)))
        self.results_message(s, rows)

    def prepared(self, s: Session, title: str, summary: str, drafts: list[Draft], publish: Pending) -> None:
        """Show a pipeline's prepared posts and wait for ``/post``."""
        s.drafts = drafts
        s.pending = publish
        body = f"**{title}**\n\n{summary}" if summary else f"**{title}**"
        s.say("assistant", body)
        s.messages[-1]["drafts"] = [draft_view(d) for d in drafts]
        s.messages[-1]["pending"] = publish.label

    # -------------------------------------------------------------- pipelines

    @staticmethod
    def split(tokens: list[str], *, limit: int) -> tuple[bool, list[str]] | None:
        """``(dry, rest)`` of ``[dry] ARG...``; None when there are too many arguments."""
        dry = [t for t in tokens if t.lower() == "dry"]
        rest = [t for t in tokens if t.lower() != "dry"]
        return None if len(dry) > 1 or len(rest) > limit else (bool(dry), rest)

    async def common_topic(self, s: Session, tokens: list[str]) -> None:
        """``/common_topic [dry] [trend]``."""
        from mediaguru.pipelines.common_topic import CommonTopicPost, CommonTopicRun  # noqa: PLC0415

        parsed = self.split(tokens, limit=1)
        if parsed is None or any(t.lower() != "trend" for t in parsed[1]):
            s.say("error", "usage: `/common_topic [dry] [trend]`")
            return
        service = CommonTopicPost(self.mg)
        topic = service.pick()
        found = await service.trending(topic) if parsed[1] else None
        prepared = CommonTopicRun(topic, await service.draft(topic, thread=s.thread, trend=found), trend=found)

        async def publish(dry_run: bool) -> None:
            image = await self._auto_image(s, prepared.drafts, dry_run=dry_run)
            run = await service.publish(prepared, dry_run=dry_run, confirm=lambda _: True, image=image)
            self.results_message(s, run.results)

        await self.stage(s, "Common topic: " + topic, found or "", prepared.drafts, publish, dry=parsed[0])

    async def arxiv(self, s: Session, tokens: list[str]) -> None:
        """``/arxiv [dry] [LINK]``."""
        try:
            from mediaguru.pipelines.arxiv import ArxivResumePost  # noqa: PLC0415
        except ImportError:
            s.say("error", '/arxiv needs: pip install "mediaguru[arxiv]"')
            return
        parsed = self.split(tokens, limit=1)
        if parsed is None:
            s.say("error", "usage: `/arxiv [dry] [LINK]`")
            return
        service = ArxivResumePost(self.mg)
        prepared = await service.prepare(parsed[1][0] if parsed[1] else None)
        a = prepared.article
        title = f"arXiv {a.id}: {a.title}"
        if prepared.already_posted:
            title += " (already in the blacklist)"
        summary = f"{', '.join(a.authors[:6])}\n\n{a.pdf_url}\n\n*{prepared.reason}*\n\n{prepared.summary}"

        async def publish(dry_run: bool) -> None:
            image = await self._auto_image(s, prepared.drafts, dry_run=dry_run)
            run = await service.publish(prepared, dry_run=dry_run, confirm=lambda _: True, image=image)
            self.results_message(s, run.results, warning=run.warning)

        await self.stage(s, title, summary, prepared.drafts, publish, dry=parsed[0])

    async def resume(self, s: Session, tokens: list[str]) -> None:
        """``/resume [dry] URI``."""
        from mediaguru.pipelines.link_resume import LinkResumePost  # noqa: PLC0415

        parsed = self.split(tokens, limit=1)
        if parsed is None or not parsed[1]:
            s.say("error", "usage: `/resume [dry] URI`")
            return
        service = LinkResumePost(self.mg)
        prepared = await service.prepare(parsed[1][0], thread=s.thread)
        doc = prepared.document
        info = f"{doc.link}\n\n*{doc.kind}, {len(doc.text)} characters*\n\n{prepared.summary}"

        async def publish(dry_run: bool) -> None:
            image = await self._auto_image(s, prepared.drafts, dry_run=dry_run)
            run = await service.publish(prepared, dry_run=dry_run, confirm=lambda _: True, image=image)
            self.results_message(s, run.results)

        await self.stage(s, "Resume: " + (doc.title or doc.kind), info, prepared.drafts, publish, dry=parsed[0])

    async def stage(
        self,
        s: Session,
        title: str,
        summary: str,
        drafts: list[Draft],
        publish: Callable[[bool], Awaitable[None]],
        *,
        dry: bool,
    ) -> None:
        """Show a prepared run; ``dry`` validates at once, otherwise it waits for ``/post``."""
        pending = Pending(f"Publish {len(drafts)} posts", publish)
        self.prepared(s, title, summary, drafts, pending)
        if dry:
            s.pending = None
            await publish(True)

    async def scheduler(self, s: Session, tokens: list[str]) -> None:
        """``/scheduler [dry] DAYS``: confirm with ``/post``, then run in the background."""
        from mediaguru.pipelines.scheduler import ScheduledPost, ScheduledResult, SchedulerPost  # noqa: PLC0415

        parsed = self.split(tokens, limit=1)
        if (
            parsed is None
            or len(parsed[1]) != 1
            or not parsed[1][0].isascii()
            or not parsed[1][0].isdigit()
            or len(parsed[1][0]) > 4
        ):
            s.say("error", "usage: `/scheduler [dry] DAYS`")
            return
        dry, days = parsed[0], int(parsed[1][0])
        service = SchedulerPost(self.mg)
        plan = service.plan(days)
        if not plan:
            s.say("system", "nothing to schedule: every hour of the scheduler has already passed today")
            return
        table = "| When | Post |\n|---|---|\n" + "\n".join(f"| {i.when:%Y-%m-%d %H:%M} | `{i.post}` |" for i in plan)

        saved_so_far: list[ScheduledResult] = []

        def done(result: ScheduledResult) -> None:
            if result.saved is not None:
                saved_so_far.append(result)
            if result.error:
                s.say("error", f"`{result.item.post}` failed: {result.error}")
                return
            saved = result.saved
            if saved is None:  # a dry run: the drafts and their validation
                s.say("assistant", f"**{result.item.post}** at {result.item.when:%H:%M}")
                s.messages[-1]["drafts"] = [draft_view(d) for d, _ in result.results]
                self.results_message(s, result.results, warning=result.warning)
                return
            s.say(
                "assistant", f"**{saved.subject}** saved for {saved.when:%Y-%m-%d %H:%M}; `run_scheduler` publishes it"
            )
            s.messages[-1]["drafts"] = [draft_view(d) for d in saved.drafts]
            if result.warning:
                s.say("error", f"warning: {result.warning}")

        async def background(dry_run: bool) -> None:  # noqa: FBT001
            def starting(item: ScheduledPost) -> None:
                verb = "validating" if dry_run else "drafting"
                s.say("system", f"{verb} {item.when:%Y-%m-%d %H:%M} `{item.post}`")

            try:
                run = await service.arun(
                    days, plan=plan, dry_run=dry_run, thread=s.thread, on_start=starting, on_result=done
                )
            except asyncio.CancelledError:
                s.say("system", stopped(dry_run))
                raise
            except MediaGuruError as exc:
                s.say("error", str(exc))
                return
            if dry_run:
                good = sum(r.ok for r in run.results)
                s.say("assistant", f"scheduler finished: {good}/{len(run.plan)} posts OK (dry run, nothing saved)")
            else:
                count = sum(r.saved is not None for r in run.results)
                s.say("assistant", f"scheduler finished: {count} posts saved; start `run_scheduler` to publish them")

        def stopped(dry_run: bool) -> str:  # noqa: FBT001
            if dry_run:
                return "scheduler stopped (dry run, nothing saved)"
            return (
                f"scheduler stopped: the {len(saved_so_far)} posts already saved stay saved and `run_scheduler` "
                "will still publish them; the others were not drafted"
            )

        async def start(dry_run: bool) -> None:  # noqa: RUF029
            validate = dry or dry_run
            task = asyncio.create_task(background(validate))
            s.background.add(task)
            task.add_done_callback(s.background.discard)
            if validate:
                s.say("system", "scheduler started: validating the posts, nothing is saved; send `/stop` to stop it")
            else:
                s.say(
                    "system",
                    "scheduler started: drafting and saving the posts for `run_scheduler` to publish; "
                    "send `/stop` to stop drafting the rest",
                )

        s.pending = Pending(f"Draft and save these {len(plan)} posts for run_scheduler to publish", start)
        s.say("assistant", f"**{len(plan)} scheduled post(s)**\n\n{table}", pending=s.pending.label)
        if dry:
            s.pending = None
            await start(True)


def create_app(mg: MediaGuru | None = None, settings: Settings | None = None) -> FastAPI:
    """Build the web chat ASGI application.

    Args:
        mg: Client to serve (default: built from ``settings``).
        settings: Settings (default ``mg.settings`` or :meth:`Settings.load`).

    Returns:
        The FastAPI app (page, JSON API, images), behind the host/origin guard.
    """
    mg, settings = routes.resolve(mg, settings)
    chat = Chat(mg)
    key = settings.env.get(routes.API_KEY_ENV)
    app = FastAPI(title="mediaguru chat", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    def allowed(request: Request) -> bool:
        if not key:
            return True
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(bearer, key) or hmac.compare_digest(request.cookies.get(COOKIE, ""), key)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.url.path == "/health":
            return await call_next(request)
        supplied = request.query_params.get("key")
        if request.url.path == "/" and key and supplied and hmac.compare_digest(supplied, key):
            response = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
            response.set_cookie(COOKIE, key, httponly=True, samesite="strict", path="/")
            return response
        if not allowed(request):
            return JSONResponse({"detail": "missing or wrong API key (open /?key=...)"}, status_code=401)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        return response

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        langs = ", ".join(settings.languages) or "single language"
        info = f"languages: {langs} · X limit {settings.x_limit} · LinkedIn limit {LINKEDIN_LIMIT} · v{__version__}"
        return PAGE.replace("{{INFO}}", escape(info))

    def sid_of(value: object) -> str | None:
        return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None

    @app.post("/api/send")
    async def send(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"detail": "invalid JSON"}, status_code=400)
        sid = sid_of(body.get("session") if isinstance(body, dict) else None)
        text = body.get("text") if isinstance(body, dict) else None
        if sid is None or not isinstance(text, str):
            return JSONResponse({"detail": "session and text are required"}, status_code=422)
        s = chat.session(sid)
        start = len(s.messages)
        await chat.handle(s, text)
        return JSONResponse({"messages": s.messages[start:]})

    @app.get("/api/messages")
    async def messages(session: str = "", since: int = 0) -> JSONResponse:
        sid = sid_of(session)
        if sid is None:
            return JSONResponse({"detail": "bad session"}, status_code=422)
        s = chat.session(sid)
        return JSONResponse({"messages": s.messages[max(since, 0) :], "busy": bool(s.background), "thread": s.thread})

    @app.post("/api/stop")
    async def stop(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"detail": "invalid JSON"}, status_code=400)
        sid = sid_of(body.get("session") if isinstance(body, dict) else None)
        if sid is None:
            return JSONResponse({"detail": "bad session"}, status_code=422)
        s = chat.session(sid)
        for task in list(s.background):
            task.cancel()
        s.pending = None
        return JSONResponse({"ok": True})

    @app.get("/image/{session}/{n}")
    async def image(session: str, n: int) -> Response:
        sid = sid_of(session)
        s = chat.sessions.get(sid) if sid else None
        if s is None or not 0 <= n < len(s.images) or not s.images[n].is_file():
            return JSONResponse({"detail": "not found"}, status_code=404)
        path = s.images[n]
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            return JSONResponse({"detail": "not found"}, status_code=404)
        return FileResponse(path)

    app.add_middleware(routes.HostOriginMiddleware, hosts=routes.allowed_hosts(settings))  # outermost
    return app
