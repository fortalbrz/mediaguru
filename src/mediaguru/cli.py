"""Typer command line behind ``mediaguru``.

Exit codes: ``0`` everything succeeded, ``1`` at least one publish/delete failed, ``2`` bad arguments, invalid
post, missing credentials/authorization or bad configuration (rendered as one red line, never a traceback).
"""  # noqa: E501

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import inspect
import json
import logging
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar
from urllib.parse import urlsplit

import typer
from rich import box
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.status import Status
from rich.table import Table
from rich.text import Text

from mediaguru import files, wizard
from mediaguru._version import __version__
from mediaguru.client import MediaGuru
from mediaguru.config import (
    EXAMPLE_TOML,
    LINKEDIN_LIMIT,
    PLATFORMS,
    X_LIMITS,
    ScheduleEntry,
    Settings,
    find_config,
    parse_schedule,
    read_dotenv,
)
from mediaguru.diagnose import Finding, diagnose as run_diagnose, has_errors, llm_info, probe_llm
from mediaguru.drafting import Draft, DraftSession, TalkSession
from mediaguru.errors import ConfigError, MediaGuruError, ValidationError
from mediaguru.fitting import FitResult, fit_drafts_sync, fit_text_sync, is_over
from mediaguru.images import IMAGE_RULES
from mediaguru.models import PostResult, Report, Visibility
from mediaguru.pipelines.publishing import PostImage, try_make_image

if TYPE_CHECKING:
    from mediaguru.scheduled_posts import SavedPost

F = TypeVar("F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)

out = Console()
err = Console(stderr=True)

SECRET_ENV = (
    "X_CLIENT_ID",
    "X_CLIENT_SECRET",
    "LINKEDIN_CLIENT_ID",
    "LINKEDIN_CLIENT_SECRET",
    "X_ACCESS_TOKEN",
    "X_REFRESH_TOKEN",
    "LINKEDIN_ACCESS_TOKEN",
    "LINKEDIN_REFRESH_TOKEN",
    "MEDIAGURU_API_KEY",
)

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help=(
        "Publish to X and LinkedIn: post, thread, schedule (the queue.json of typed posts), serve, chat (LLM drafts"
        " and pipelines), scheduler; scheduled_list, run_scheduler and review list, publish and re-check the posts"
        " saved by /schedule or scheduler; auto_response answers the comments on the account's X posts."
    ),
)
schedule_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Queue typed posts for later (the separate queue.json). Posts saved by /schedule, the HH:MM answer or"
        " scheduler are listed by scheduled_list, checked by review and published by run_scheduler."
    ),
)
config_app = typer.Typer(no_args_is_help=True, help="Inspect or create the configuration.")
app.add_typer(schedule_app, name="schedule")
app.add_typer(config_app, name="config")

ToOpt = Annotated[list[str] | None, typer.Option("--to", "-t", help="Platform(s): x, linkedin. Default: configured.")]  # noqa: E501
MediaOpt = Annotated[list[Path] | None, typer.Option("--media", "-m", help="Image/video file; repeatable.")]  # noqa: E501
AltOpt = Annotated[str | None, typer.Option("--alt", help="Alt text for the media.")]
DryOpt = Annotated[bool, typer.Option("--dry-run", help="Validate only; send nothing.")]
GenImageOpt = Annotated[
    str | None,
    typer.Option(
        "--generate-image",
        "-g",
        help="Generate the image from this prompt with pyllmrouter (not with --media).",
    ),
]
MarkdownOpt = Annotated[bool, typer.Option("--markdown/--plain", help="Convert Markdown per platform.")]  # noqa: E501


# ---------------------------------------------------------------------- plumbing


def _guard(fn: F) -> F:
    """Turn ``MediaGuruError`` into one red line and exit code 2."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except MediaGuruError as exc:
            err.print(Text(f"error: {exc}", style="red"))
            raise typer.Exit(2) from exc

    return wrapper  # type: ignore[return-value]


def _show_version(value: bool) -> None:
    """``--version``: print ``mediaguru X.Y.Z`` (from pyproject.toml) and exit."""
    if value:
        typer.echo(f"mediaguru {__version__}")
        raise typer.Exit


@app.callback()
def root(
    ctx: typer.Context,
    *,
    json_out: Annotated[bool, typer.Option("--json", help="Machine readable output.")] = False,
    config: Annotated[Path | None, typer.Option("--config", help="Config file (default: auto-detect).")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    version: Annotated[  # ruff: ignore[unused-function-argument]  (handled by the eager callback)
        bool,
        typer.Option("--version", "-V", callback=_show_version, is_eager=True, help="Show the version and exit."),
    ] = False,
) -> None:
    """Global options."""
    logging.getLogger("mediaguru").setLevel(logging.DEBUG if verbose else logging.WARNING)
    ctx.obj = {"json": json_out, "config": config}


def _settings(ctx: typer.Context) -> Settings:
    """Load the effective settings."""
    return Settings.load(ctx.obj["config"])


def _mg(ctx: typer.Context, settings: Settings | None = None) -> MediaGuru:
    """Build the client for this invocation."""
    return MediaGuru(settings or _settings(ctx))


def _json(ctx: typer.Context) -> bool:
    """True when ``--json`` was given."""
    return bool(ctx.obj["json"])


def _emit(data: object) -> None:
    """Print JSON."""
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _refresh_settings(ctx: typer.Context, mg: MediaGuru, *fields: str) -> None:
    """Pick up ``config.toml`` edits made after the chat started, for the ``fields`` that are still empty.

    The chat reads the configuration once, so a ``common_topics`` or ``scheduler`` added while it runs was invisible
    until a restart ("no topics to post about" although the file has them). A field that already has a value keeps it
    (the chat is consistent with what it showed in its banner); an unreadable file leaves the settings as they are.
    """
    empty = [f for f in fields if not getattr(mg.settings, f)]
    if not empty:
        return
    try:
        fresh = Settings.load(ctx.obj["config"])
    except MediaGuruError:
        return
    found = {f: getattr(fresh, f) for f in empty if getattr(fresh, f)}
    if found:
        mg.settings = dataclasses.replace(mg.settings, **found)


def _names(mg: MediaGuru, to: list[str] | None) -> tuple[str, ...]:
    """Resolve and validate the target platforms."""
    names = tuple(to or mg.settings.platforms)
    bad = [n for n in names if n not in PLATFORMS]
    if bad:
        raise ValidationError(f"unknown platform(s) {bad}; expected one of {PLATFORMS}")
    return names


def _read_text(text: str | None, file: Path | None) -> str:
    """Return the post text from the argument or ``--file``."""
    if (text is None) == (file is None):
        raise ValidationError("give the text as an argument or with --file (not both)")  # noqa: TRY003
    if file is None:
        return str(text)
    try:
        return file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"cannot read {file}: {exc.strerror or exc}") from exc  # noqa: TRY003


def _format(text: str, platform: str, *, markdown: bool) -> str:
    """Markdown -> platform text (lazy import)."""
    if not markdown:
        return text
    from mediaguru.markup import format_text  # noqa: PLC0415

    return format_text(text, platform=platform)


def _show_report(report: Report) -> None:
    """Render a report as a table."""
    table = Table("platform", "status", "id", "url / error")
    for r in report.results:
        status = Text("ok" if r.ok else "FAILED", style="green" if r.ok else "red")
        if r.dry_run:
            status = Text("dry-run ok", style="cyan")
        table.add_row(r.platform, status, r.id or "-", Text(r.url or r.error or "-"))
    out.print(table)


def _error(exc: object) -> None:
    """Print an error as one red line, whatever it contains (a page can put ``[/x]`` in a message)."""
    err.print(Text(str(exc), style="red"))


def _exit_for(ok: bool) -> None:
    """Exit 1 when something failed."""
    if not ok:
        raise typer.Exit(1)


# ---------------------------------------------------------------------- chat

CHAT_WORDS = frozenset(
    {
        "post",
        "schedule",
        "dry",
        "write",
        "arxiv",
        "resume",
        "github",
        "common_topic",
        "scheduler",
        "thread",
        "image",
        "help",
        "quit",
        "exit",
    }
)


def _normalize_command(line: str) -> str:
    """``\\arxiv`` (a backslash, easy to type on Windows) means ``/arxiv``; other lines are left alone."""
    head, _, rest = line.partition(" ")
    if head.startswith("\\") and head[1:].lower() in CHAT_WORDS:
        return f"/{head[1:]}{' ' + rest if rest else ''}"
    return line


CHAT_COMMANDS = (
    (
        "/write SUBJECT",
        "write the posts (LinkedIn + X, per language) about SUBJECT; again to revise them (/write make it shorter)",
    ),
    (
        "/post [x|linkedin] [lang ...]",
        "publish the drafts (all, or only those matching the filters) after confirmation",
    ),
    (
        "/schedule [x|linkedin] [lang ...] HH:MM",
        "save the drafts to publish at HH:MM; run_scheduler sends them (24h, local; tomorrow if already past)",
    ),
    ("/dry [x|linkedin] [lang ...]", "validate against the platforms, send nothing"),
    (
        "/arxiv [dry] [LINK]",
        "summarize and publish a paper: the arXiv or PDF LINK you give (Google Drive too), else one it finds",
    ),
    ("/resume [dry] URI", "read the page, PDF or X post at URI, summarize it and post it with the original link"),
    (
        "/github [dry] URI | trend [SUBJECT;...]",
        "post a GitHub repository summary (from its README), its link and 2 to 4 hashtags; trend: a new popular one",
    ),
    (
        "/scheduler [dry] DAYS",
        "draft and save now what the scheduler setting lists for DAYS days (today included); run_scheduler posts it",
    ),
    (
        "/common_topic [dry] [trend]",
        "post about a random common_topic, or with trend about what is trending on it (web search); asks first",
    ),
    ("/thread [on|off]", "draft the X post as a thread (x_thread_prompt) instead of a single post (x_prompt)"),
    ("/image PATH | gen [prompt] | off", "attach a file or a generated image (pyllmrouter) to every post"),
    ("/help", "show this help"),
    ("/quit", "leave"),
)
PLATFORM_STYLE = {"linkedin": "dodger_blue1", "x": "grey85"}


def _chat_help() -> Table:
    """The command reference shown by ``/help`` and at start-up."""
    table = Table(box=box.SIMPLE_HEAD, title_justify="left", pad_edge=False)
    table.add_column("Command", style="bold cyan", no_wrap=True)
    table.add_column("What it does", overflow="fold")
    for command, what in CHAT_COMMANDS:
        table.add_row(escape(command), what)
    return table


def _chat_banner(settings: Settings) -> Panel:
    """Welcome panel: what the chat does and the active settings."""
    langs = ", ".join(settings.languages) or "single language"
    image = "on" if settings.create_image else "off"
    llm = llm_info(settings)
    if llm.get("pyllmrouter") is None:
        versions = f"mediaguru {__version__} | pyllmrouter: not installed"
        models = ""
    else:
        versions = f"mediaguru {__version__} | pyllmrouter {llm['pyllmrouter']}"
        models = (
            f"LLM: {llm.get('provider')} / {llm.get('model')} | "
            f"image: {llm.get('image_provider')} / {llm.get('image_model')}"
        )
    body = Group(
        Text(versions + (f"\n{models}" if models else ""), style="dim"),
        Text('Just chat, or type /write SUBJECT (for example "/write market risk management") to draft posts.'),
        Text(
            f"languages: {langs} | X limit: {settings.x_limit} | LinkedIn limit: {LINKEDIN_LIMIT} | image: {image}",
            style="dim",
        ),
        _chat_help(),
    )
    return Panel(body, title="[bold]mediaguru chat[/bold]", title_align="left", border_style="cyan")


def _select(drafts: list[Draft], tokens: list[str]) -> list[Draft]:
    """Drafts matching ``tokens``: platform names and/or language tags (case-insensitive); none = all."""
    wanted = {t.lower() for t in tokens}
    platforms = wanted & set(PLATFORMS)
    languages = wanted - platforms
    return [
        d
        for d in drafts
        if (not platforms or d.platform in platforms) and (not languages or (d.language or "").lower() in languages)
    ]


def _show_drafts(drafts: list[Draft]) -> None:
    """Print one panel per draft: platform, language, length/limit, problems."""
    for d in drafts:
        color = PLATFORM_STYLE.get(d.platform, "white")
        title = Text.assemble(
            (d.platform.upper() + (" THREAD" if d.thread else ""), f"bold {color}"),
            (f"  {d.language}" if d.language else "", "bold"),
        )
        usage = Text(f"{d.length}/{d.limit}", style="green" if d.ok else "bold red")
        body = Text(d.text)
        if d.thread:
            body = Text("\n\n").join(
                Text.assemble((f"{i}/{len(d.parts)} ", "dim"), tweet) for i, tweet in enumerate(d.parts, 1)
            )
        for problem in d.problems:
            body.append(f"\n! {problem}", style="red")
        out.print(
            Panel(
                body,
                title=title,
                title_align="left",
                subtitle=usage,
                subtitle_align="right",
                border_style=color if d.ok else "red",
                padding=(1, 2),
            )
        )


def _make_image(settings: Settings, prompt: str) -> tuple[Path, str]:
    """Generate an image for ``prompt`` (``pyllmrouter``); returns the file and the alt text to use.

    Raises:
        ConfigError: No image backend is available or it failed (nothing has been published yet).
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru import images

    got = images.generate_image(settings, prompt)
    err.print(f"generated image ({got.provider}/{got.model}): {got.path}", soft_wrap=True, highlight=False)
    return got.path, images.alt_for(prompt)


@dataclasses.dataclass
class _ChatImage:
    """The image attached to the chat's posts (a file you chose or one that was generated)."""

    path: Path | None = None
    alt: str | None = None


def _image_command(mg: MediaGuru, session: DraftSession, image: _ChatImage, arg: str, last: str) -> None:
    """``/image`` (status), ``/image off``, ``/image gen [prompt]`` or ``/image PATH``."""
    word, _, rest = arg.partition(" ")
    if not arg:
        out.print(
            f"image: {image.path}" if image.path else "image: none (/image PATH, /image gen [prompt])", highlight=False
        )
    elif word == "off" and not rest:
        image.path = image.alt = None
        out.print("image removed")
    elif word == "gen":
        prompt = (
            rest.strip()
            or session.image_prompt
            or (f"An illustration for a social media post about: {last}. {IMAGE_RULES}")
        )
        image.path, image.alt = _make_image(mg.settings, prompt)
    else:
        path = Path(arg.strip('"')).expanduser()
        if not path.is_file():
            err.print(f"[red]not a file: {escape(str(path))}[/red]", highlight=False)
            return
        image.path, image.alt = path, None
        out.print(f"image: {path}", highlight=False)


_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def _schedule_args(tokens: list[str], now: datetime | None = None) -> tuple[list[str], datetime] | None:
    """Arguments of ``/schedule [x|linkedin] [lang ...] HH:MM``: ``(filters, when)``, or None when invalid.

    ``when`` is the next local occurrence of HH:MM: today when it is still ahead, otherwise tomorrow.
    """
    if not tokens or not (m := _TIME_RE.fullmatch(tokens[-1])) or not tokens[-1].isascii():
        return None
    hour, minute = int(m[1]), int(m[2])
    if hour > 23 or minute > 59:  # noqa: PLR2004
        return None
    current = now or datetime.now()  # noqa: DTZ005
    when = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= current:
        when += timedelta(days=1)
    return tokens[:-1], when


def _fit_blocking(settings: Settings, drafts: Sequence[Draft]) -> FitResult:
    """:func:`fit_drafts_sync`, also from inside a running event loop (a pipeline's confirm step saves from one).

    Returns:
        What the fit did; it never raises for a draft.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fit_drafts_sync(settings, drafts)
    with ThreadPoolExecutor(max_workers=1) as pool:  # asyncio.run needs a thread of its own here
        return pool.submit(fit_drafts_sync, settings, drafts).result()


def _save_for_later(
    mg: MediaGuru, drafts: Sequence[Draft], when: datetime, *, subject: str, image: PostImage | None
) -> SavedPost:
    """Save the drafts (and a copy of the image) for ``run_scheduler`` to publish at ``when``; sends nothing.

    The CLI's one place that saves a post for later (the scheduler's ``SchedulerPost.store.add`` writes the same store
    too, with drafts that already went through the fit of ``adraft``). A draft over its limit is shortened with the LLM
    first (one stderr note each); one that cannot be shortened is saved as it is, with a stderr note, and the runner
    reports it.

    Args:
        mg: The client (its ``settings.data_dir`` holds the store).
        drafts: The drafts to publish; at least one.
        when: Naive local time at which to publish.
        subject: What the post is about.
        image: Attached to every post.

    Returns:
        The saved post.

    Raises:
        ConfigError: The post could not be written (disk full, read-only folder, image gone...).
    """
    fit = _fit_blocking(mg.settings, drafts)
    for old, new in zip(drafts, fit.drafts, strict=True):
        if new is not old:
            label = f"{new.platform}/{new.language}" if new.language else new.platform
            err.print(Text(f"fitted {label} to {new.length}/{new.limit}", style="yellow"), soft_wrap=True)
    for label, reason in fit.failed:
        err.print(Text(f"{label}: could not shorten the text: {reason}", style="yellow"), soft_wrap=True)
    try:
        saved = _scheduled_store(mg.settings).add(
            when, subject, fit.drafts, image=image.path if image else None, alt=(image.alt or None) if image else None
        )
    except OSError as exc:
        raise ConfigError(f"cannot save the post: {exc}") from exc  # noqa: TRY003
    out.print(
        Text(
            f"saved for {when:%Y-%m-%d %H:%M}: {subject} (mediaguru run_scheduler must be running to publish it)",
            style="green",
        ),
        soft_wrap=True,
    )
    return saved


ConfirmAnswer = Literal["now", "saved", "no"]


def _confirm_or_schedule(
    mg: MediaGuru, drafts: Sequence[Draft], *, subject: str, image: PostImage | None
) -> ConfirmAnswer:
    """Ask "Publish N posts?"; on no, ask for an HH:MM and save the drafts for then (anything else saves nothing).

    Returns:
        ``"now"`` to publish now (only this one publishes), ``"saved"`` when saved for later, ``"no"`` otherwise.

    Raises:
        ConfigError: The answer was a time but the post could not be saved.
    """  # ruff: ignore[docstring-extraneous-exception]
    linkedin = sum(d.platform == "linkedin" for d in drafts)
    counts = f"{len(drafts)} posts ({linkedin} LinkedIn, {len(drafts) - linkedin} X)"
    try:
        if typer.confirm(f"Publish {counts}?"):
            return "now"
        answer = typer.prompt(f"Schedule {counts}? [HH:MM]", default="", show_default=False).strip()
    except typer.Abort:
        return "no"
    if (parsed := _schedule_args([answer]) if answer else None) is None:
        return "no"
    _save_for_later(mg, drafts, parsed[1], subject=subject, image=image)
    return "saved"


def _publish_drafts(  # noqa: PLR0911, PLR0912, PLR0913
    mg: MediaGuru,
    drafts: list[Draft],
    tokens: list[str],
    *,
    dry_run: bool,
    yes: bool,
    image: _ChatImage,
    at: datetime | None = None,
    subject: str = "",
) -> bool:
    """Publish (or validate) the selected drafts, one post each; True when nothing failed.

    With ``at`` (``/schedule``) the selected drafts are saved for ``run_scheduler`` to publish then; nothing is sent.
    An HH:MM answer to the "Schedule?" question saves them the same way. ``subject`` names the saved post (the
    ``/write`` argument); empty means the start of the first selected draft.

    Raises:
        ConfigError: The drafts were to be saved but could not be.
    """  # ruff: ignore[docstring-extraneous-exception]
    if not drafts:
        out.print("[yellow]nothing drafted yet: describe the post first[/yellow]")
        return True
    chosen = _select(drafts, tokens)
    if not chosen:
        out.print("[yellow]no draft matches " + " ".join(tokens) + "[/yellow]")
        return True
    if blocked := [d for d in chosen if not d.ok]:
        for d in blocked:
            err.print(f"[red]{d.platform} {d.language or ''}: {escape('; '.join(d.problems))}[/red]")
        err.print("[red]nothing sent: ask the LLM to shorten those posts first[/red]")
        return True
    subject = subject or chosen[0].text[:80]
    post_image = PostImage(image.path, image.alt or "") if image.path else None
    if at is not None:
        _save_for_later(mg, chosen, at, subject=subject, image=post_image)
        return True
    if not (dry_run or yes) and _confirm_or_schedule(mg, chosen, subject=subject, image=post_image) != "now":
        return True
    ok = True
    for d in chosen:
        extra: dict[str, Any] = {"alt": image.alt} if image.path and image.alt else {}
        if d.thread:
            reports = mg.post_thread(d.parts, dry_run=dry_run)
            results = [r for rep in reports for r in rep.results]
            ok = ok and len(reports) == len(d.parts) and all(rep.ok for rep in reports)
        else:
            report = mg.post(d.text, [image.path] if image.path else None, to=[d.platform], dry_run=dry_run, **extra)
            results = list(report.results)
        for r in results:
            ok = ok and r.ok
            _print_result(d, r)
    return ok


def _pipeline_args(cmd: str, tokens: list[str]) -> tuple[bool, str | None] | None:
    """Arguments of ``/arxiv [dry] [LINK]``, ``/resume [dry] URI`` and ``/common_topic [dry] [trend]``.

    Returns:
        ``(dry_run, link)``; for ``/common_topic`` the second item is ``"trend"`` or None. None when the arguments
        are invalid (``/resume`` needs its URI, ``/common_topic`` takes only ``trend``).
    """
    dry = [t for t in tokens if t.lower() == "dry"]
    rest = [t for t in tokens if t.lower() != "dry"]
    if cmd == "/common_topic":
        if len(dry) > 1 or len(rest) > 1 or (rest and rest[0].lower() != "trend"):
            return None
        return bool(dry), ("trend" if rest else None)
    if len(dry) > 1 or len(rest) > 1 or (cmd == "/resume" and not rest):
        return None
    return bool(dry), (rest[0] if rest else None)


async def _auto_image(settings: Settings, drafts: list[Draft], *, dry_run: bool) -> PostImage | None:
    """The image of a pipeline's posts when ``[llm] image`` is on (never on a dry run); None when it cannot be made."""
    if dry_run or not settings.create_image:
        return None
    with out.status("[cyan]making the image...[/cyan]", spinner="dots"):
        got = await try_make_image(settings, drafts)
    if got:
        err.print(f"image: {got.path}", soft_wrap=True, highlight=False)
    else:
        err.print("[yellow]no image: the posts go out without it[/yellow]")
    return got


@dataclasses.dataclass
class _Confirmer:
    """The "Publish N posts?" question of the pipelines (a run object with ``drafts``); ``yes`` always agrees.

    An HH:MM answer saves ``run.drafts`` with ``subject`` and ``image`` for ``run_scheduler`` and publishes nothing
    now; ``after_save`` then runs (``/arxiv`` and ``/github`` blacklist what was saved, so it is not picked again)
    and ``saved`` turns True, so the command does not add "nothing sent" under the "saved for" line.
    """

    yes: bool
    mg: MediaGuru
    subject: str
    image: PostImage | None
    after_save: Callable[[], None] | None = None
    saved: bool = False

    def __call__(self, run: Any) -> bool:
        """Ask (unless ``yes``); True to publish now."""
        if self.yes:
            return True
        answer = _confirm_or_schedule(self.mg, run.drafts, subject=self.subject, image=self.image)
        if answer == "saved":
            self.saved = True
            if self.after_save is not None:
                try:
                    self.after_save()
                except MediaGuruError as exc:  # the post is saved either way: a stale blacklist is a warning
                    err.print(f"[yellow]warning: saved, but {escape(str(exc))}[/yellow]", highlight=False)
        return answer == "now"


def _nothing_sent(asked: Sequence[_Confirmer]) -> None:
    """Say "nothing sent" after a pipeline that published nothing, unless its posts were saved for later."""
    if not any(c.saved for c in asked):
        out.print("nothing sent")


def _common_topic_command(mg: MediaGuru, *, dry_run: bool, yes: bool, thread: bool, trend: bool = False) -> bool:
    """``/common_topic``: run the ``CommonTopicPost`` pipeline; True when nothing failed.

    Raises:
        MediaGuruError: Nothing could be prepared (no topics configured, no LLM...); nothing was published.
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru.pipelines.common_topic import CommonTopicPost, CommonTopicRun  # noqa: PLC0415

    service = CommonTopicPost(mg)
    asked: list[_Confirmer] = []

    async def go() -> CommonTopicRun:
        topic = service.pick()
        out.print(Panel(Text(topic, style="bold"), title="common topic", title_align="left", border_style="magenta"))
        found = None
        if trend:
            with out.status("[cyan]searching the web for what is trending...[/cyan]", spinner="dots"):
                found = await service.trending(topic)
            out.print(Panel(Text(found), title="trending", title_align="left", border_style="yellow"))
        with out.status("[cyan]writing the posts...[/cyan]", spinner="dots"):
            prepared = CommonTopicRun(topic, await service.draft(topic, thread=thread, trend=found), trend=found)
        _show_drafts(prepared.drafts)
        image = await _auto_image(mg.settings, prepared.drafts, dry_run=dry_run)
        confirm = _Confirmer(yes=yes, mg=mg, subject=topic, image=image)
        asked.append(confirm)
        return await service.publish(prepared, dry_run=dry_run, confirm=confirm, image=image)

    run = asyncio.run(go())
    ok = True
    for draft, results in run.results:
        for r in results:
            ok = ok and r.ok
            _print_result(draft, r)
    if not run.results:
        _nothing_sent(asked)
    return ok


def _arxiv_command(mg: MediaGuru, *, dry_run: bool, yes: bool, link: str | None = None) -> bool:
    """``/arxiv``: run the ``ArxivResumePost`` pipeline; True when nothing failed (a declined publish is not a failure).

    Raises:
        MediaGuruError: Nothing could be prepared (no network, no LLM, no new paper...); nothing was published.
    """  # ruff: ignore[docstring-extraneous-exception]
    try:
        from mediaguru.pipelines.arxiv import ArxivResumePost, ArxivRun  # noqa: PLC0415
    except ImportError as exc:
        raise ConfigError('/arxiv needs: pip install "mediaguru[arxiv]"') from exc  # noqa: TRY003

    service = ArxivResumePost(mg)
    asked: list[_Confirmer] = []

    async def go() -> ArxivRun:
        with out.status("[cyan]searching arXiv, reading the paper, writing the posts...[/cyan]", spinner="dots"):
            prepared = await service.prepare(link)
        a = prepared.article
        if prepared.already_posted:
            err.print("[yellow]this paper is already in the blacklist (posted before)[/yellow]")
        out.print(
            Panel(
                Text.assemble(
                    (a.title, "bold"), f"\n{', '.join(a.authors[:6])}\n{a.pdf_url}", ("\n" + prepared.reason, "italic")
                ),
                title=f"arXiv {a.id}  {a.published}",
                title_align="left",
                border_style="magenta",
            )
        )
        out.print(
            Panel(Text(prepared.summary), title=f"summary ({len(prepared.summary)} characters)", title_align="left")
        )
        _show_drafts(prepared.drafts)
        image = await _auto_image(mg.settings, prepared.drafts, dry_run=dry_run)

        def blacklist() -> None:
            service.blacklist.add(a)
            out.print(f"[green]{a.id} added to the blacklist[/green] ({service.blacklist.path})", highlight=False)

        confirm = _Confirmer(yes=yes, mg=mg, subject=a.title, image=image, after_save=blacklist)
        asked.append(confirm)
        return await service.publish(prepared, dry_run=dry_run, confirm=confirm, image=image)

    run = asyncio.run(go())
    ok = True
    for draft, results in run.results:
        for r in results:
            ok = ok and r.ok
            _print_result(draft, r)
    if run.warning:
        err.print(f"[yellow]warning: {run.warning}[/yellow]", highlight=False)
    if run.published and not run.warning:
        out.print(f"[green]{run.article.id} added to the blacklist[/green] ({service.blacklist.path})", highlight=False)
    elif not run.results:
        _nothing_sent(asked)
    return ok


def _resume_command(mg: MediaGuru, *, link: str, dry_run: bool, yes: bool, thread: bool) -> bool:
    """``/resume``: run the ``LinkResumePost`` pipeline; True when nothing failed.

    Raises:
        MediaGuruError: Nothing could be prepared (bad link, nothing readable there, no LLM...); nothing was published.
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru.pipelines.link_resume import LinkResumePost, LinkResumeRun  # noqa: PLC0415

    service = LinkResumePost(mg)
    asked: list[_Confirmer] = []

    async def go() -> LinkResumeRun:
        with out.status("[cyan]reading the link, writing the posts...[/cyan]", spinner="dots"):
            prepared = await service.prepare(link, thread=thread)
        doc = prepared.document
        out.print(
            Panel(
                Text.assemble(
                    (doc.title or doc.kind, "bold"),
                    f"\n{doc.link}",
                    (f"\n{doc.kind}, {len(doc.text)} characters", "italic"),
                ),
                title="resume",
                title_align="left",
                border_style="magenta",
            )
        )
        out.print(
            Panel(Text(prepared.summary), title=f"summary ({len(prepared.summary)} characters)", title_align="left")
        )
        _show_drafts(prepared.drafts)
        image = await _auto_image(mg.settings, prepared.drafts, dry_run=dry_run)
        confirm = _Confirmer(yes=yes, mg=mg, subject=doc.title or doc.link, image=image)
        asked.append(confirm)
        return await service.publish(prepared, dry_run=dry_run, confirm=confirm, image=image)

    run = asyncio.run(go())
    ok = True
    for draft, results in run.results:
        for r in results:
            ok = ok and r.ok
            _print_result(draft, r)
    if not run.results:
        _nothing_sent(asked)
    return ok


def _github_args(text: str) -> tuple[bool, bool, str] | None:
    """Arguments of ``/github [dry] URI`` and ``/github [dry] trend [SUBJECT[;SUBJECT...]]``.

    Returns:
        ``(dry_run, trend, target)``, or None when invalid (no URI, or more than one word after a URI).
    """
    word, _, rest = text.strip().partition(" ")
    dry = word.lower() == "dry"
    body = rest.strip() if dry else text.strip()
    from mediaguru.pipelines.github import parse_target  # noqa: PLC0415

    trend, target = parse_target(body)
    if not trend and (not target or " " in target):
        return None
    return dry, trend, target


def _github_command(mg: MediaGuru, *, target: str, trend: bool, dry_run: bool, yes: bool, thread: bool) -> bool:
    """``/github``: run the ``GithubPost`` pipeline; True when nothing failed.

    Raises:
        MediaGuruError: Nothing could be prepared (bad address, nothing new, no README, no LLM...); nothing was sent.
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru.pipelines.github import GithubPost, GithubRun  # noqa: PLC0415

    service = GithubPost(mg)
    asked: list[_Confirmer] = []

    async def go() -> GithubRun:
        with out.status("[cyan]reading the repository, writing the posts...[/cyan]", spinner="dots"):
            prepared = await service.prepare(target, trend=trend, thread=thread)
        repo = prepared.repo
        out.print(
            Panel(
                Text.assemble(
                    (repo.full_name, "bold"),
                    f"\n{repo.link}",
                    (f"\n{repo.stars} stars" + (f", {repo.language}" if repo.language else ""), "italic"),
                    (f"\nsubject: {prepared.subject}" if prepared.subject else ""),
                ),
                title="github",
                title_align="left",
                border_style="magenta",
            )
        )
        out.print(
            Panel(Text(prepared.summary), title=f"summary ({len(prepared.summary)} characters)", title_align="left")
        )
        _show_drafts(prepared.drafts)
        image = await _auto_image(mg.settings, prepared.drafts, dry_run=dry_run)

        def blacklist() -> None:
            service.blacklist.add(repo)
            out.print(f"[green]{escape(repo.full_name)} added to the blacklist[/green]", highlight=False)

        confirm = _Confirmer(yes=yes, mg=mg, subject=repo.full_name, image=image, after_save=blacklist)
        asked.append(confirm)
        return await service.publish(prepared, dry_run=dry_run, confirm=confirm, image=image)

    run = asyncio.run(go())
    ok = True
    for draft, results in run.results:
        for r in results:
            ok = ok and r.ok
            _print_result(draft, r)
    if run.warning:
        err.print(f"[yellow]warning: {escape(run.warning)}[/yellow]", highlight=False)
    if run.published and not run.warning:
        out.print(f"[green]{escape(run.repo.full_name)} added to the blacklist[/green]", highlight=False)
    elif not run.results:
        _nothing_sent(asked)
    return ok


def _scheduler_args(tokens: list[str]) -> tuple[bool, int] | None:
    """Arguments of ``/scheduler [dry] DAYS`` (draft and save DAYS days of posts): ``(dry_run, days)``, or None."""
    dry = [t for t in tokens if t.lower() == "dry"]
    rest = [t for t in tokens if t.lower() != "dry"]
    if len(dry) > 1 or len(rest) != 1 or not rest[0].isascii() or not rest[0].isdigit() or len(rest[0]) > 4:  # noqa: PLR2004
        return None
    return bool(dry), int(rest[0])


def _scheduler_command(
    mg: MediaGuru,
    *,
    days: int,
    dry_run: bool,
    yes: bool,
    thread: bool,
    schedule: tuple[ScheduleEntry, ...] | None = None,
) -> bool:
    """``/scheduler``: draft and save the posts with ``SchedulerPost`` (``run_scheduler`` publishes them).

    Returns:
        True when every post was saved (dry run: validated).

    Raises:
        MediaGuruError: Nothing could be scheduled (no ``scheduler`` setting, bad number of days); nothing was saved.
    """  # ruff: ignore[docstring-extraneous-exception]
    from mediaguru.pipelines.scheduler import ScheduledPost, ScheduledResult, SchedulerPost  # noqa: PLC0415

    service = SchedulerPost(mg, schedule=schedule)
    plan = service.plan(days)
    if not plan:
        out.print("[yellow]nothing to schedule: every hour of the scheduler has already passed today[/yellow]")
        return True
    table = Table(box=box.SIMPLE_HEAD, title=f"{len(plan)} scheduled post(s)", title_justify="left")
    table.add_column("When", style="bold cyan")
    table.add_column("Post")
    for item in plan:
        table.add_row(item.when.strftime("%Y-%m-%d %H:%M"), escape(item.post))
    out.print(table)
    if not (dry_run or yes):
        try:
            if not typer.confirm(f"Draft and save these {len(plan)} posts for run_scheduler to publish?"):
                out.print("nothing scheduled")
                return True
        except typer.Abort:  # no answer (input closed, Ctrl+C): nothing was confirmed, so nothing runs
            err.print("[yellow]nothing scheduled: no confirmation (use --yes to skip the question)[/yellow]")
            return False

    total = len(plan)
    position = {id(item): i for i, item in enumerate(plan, 1)}
    live: list[Any] = []  # the spinner shown while a post is drafted (so a long LLM run never looks frozen)

    def tag(item: ScheduledPost) -> str:
        return f"[{position.get(id(item), '?')}/{total}]"

    def starting(item: ScheduledPost) -> None:
        verb = "validating" if dry_run else "drafting"
        out.print(f"[cyan]{tag(item)} {verb} {item.when:%Y-%m-%d %H:%M}[/cyan] {escape(item.post)}", highlight=False)
        if err.is_terminal:  # no animation in logs or pipes: the printed lines are enough
            status = out.status(f"[cyan]{tag(item)} {escape(item.post)}: drafting, this can take a minute...[/cyan]")
            status.start()
            live.append(status)

    def done(result: ScheduledResult) -> None:
        while live:
            live.pop().stop()
        item = result.item
        if result.error:
            err.print(f"[red]{tag(item)} {escape(item.post)} failed: {escape(result.error)}[/red]", highlight=False)
            return
        if result.saved is not None:
            saved = result.saved
            _show_drafts(list(saved.drafts))
            out.print(
                f"[green]{tag(item)}[/green] {escape(saved.subject)}: saved {saved.when:%Y-%m-%d %H:%M}, "
                f"image {'yes' if saved.has_image else 'no'}",
                highlight=False,
            )
        else:
            _show_drafts([d for d, _ in result.results])
            answers = [(d, r) for d, rs in result.results for r in rs]
            for draft, r in answers:
                _print_result(draft, r)
            color = "green" if result.ok else "red"
            good = sum(r.ok for _, r in answers)
            out.print(
                f"[{color}]{tag(item)} {escape(item.post)}: {good}/{len(answers)} platform post(s) OK[/{color}]",
                highlight=False,
            )
        if result.warning:
            err.print(f"[yellow]warning: {escape(result.warning)}[/yellow]", highlight=False)

    try:
        run = asyncio.run(
            service.arun(days, plan=plan, dry_run=dry_run, thread=thread, on_start=starting, on_result=done)
        )
    except KeyboardInterrupt:
        while live:
            live.pop().stop()
        err.print("[yellow]scheduler stopped: the posts already saved stay saved, the others were not drafted[/yellow]")
        return False
    if dry_run:
        out.print(
            f"scheduler finished: {sum(r.ok for r in run.results)}/{len(run.plan)} posts OK (dry run, nothing saved)"
        )
    else:
        saved = sum(r.saved is not None for r in run.results)
        out.print(f"{saved} posts saved; start run_scheduler to publish them")
    return run.ok


def _print_result(d: Draft, r: PostResult) -> None:
    """One line: whether a post succeeded and where."""
    mark = "[bold green]OK[/]" if r.ok else "[bold red]FAILED[/]"
    detail = "dry-run" if r.dry_run else r.url or r.error or ""
    out.print(f"{mark} [bold]{r.platform}[/] {d.language or ''} {escape(detail)}", soft_wrap=True)


@app.command()
@_guard
def chat(  # ruff: ignore[too-many-branches]
    ctx: typer.Context,
    *,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Do not ask before publishing (/post, the pipelines and /scheduler).")
    ] = False,
) -> None:
    """Chat with an LLM; /write drafts posts (LinkedIn + X, per configured language), /post publishes them."""
    mg = _mg(ctx)
    session = DraftSession(mg.settings)
    talk = TalkSession(mg.settings)
    drafts: list[Draft] = []
    image, last, thread_mode = _ChatImage(), "", False
    all_ok = True
    out.print(_chat_banner(mg.settings))
    while True:
        try:
            line = typer.prompt(typer.style("you", fg="cyan", bold=True), prompt_suffix=" > ").strip()
        except typer.Abort:
            break
        line = _normalize_command(line)
        if line.startswith("/"):
            cmd, *tokens = line.split()
            if cmd in {"/quit", "/exit"}:
                break
            if cmd == "/help":
                out.print(_chat_help())
            elif cmd == "/write":
                subject = line.partition(" ")[2].strip()
                if not subject:
                    err.print("[red]usage: /write SUBJECT[/red]")
                else:
                    try:
                        drafts = _write_command(mg, session, image, subject, thread=thread_mode)
                        last = subject
                    except MediaGuruError as exc:
                        _error(exc)
            elif cmd in {"/post", "/dry", "/schedule"}:
                when = _schedule_args(tokens) if cmd == "/schedule" else (tokens, None)
                if when is None:
                    err.print("[red]usage: /schedule \\[x|linkedin] \\[lang ...] HH:MM (for example 14:30)[/red]")
                    continue
                try:
                    sent = _publish_drafts(
                        mg, drafts, when[0], dry_run=cmd == "/dry", yes=yes, image=image, at=when[1], subject=last
                    )
                    all_ok = sent and all_ok
                except MediaGuruError as exc:
                    _error(exc)
            elif cmd in {"/arxiv", "/resume", "/common_topic"} and (parsed := _pipeline_args(cmd, tokens)) is None:
                usage = {"/arxiv": " \\[dry] \\[LINK]", "/resume": " \\[dry] URI"}.get(cmd, " \\[dry] \\[trend]")
                err.print(f"[red]usage: {escape(cmd)}{usage}[/red]")
            elif cmd == "/arxiv":
                try:
                    dry, link = parsed or (False, None)
                    all_ok = _arxiv_command(mg, dry_run=dry, yes=yes, link=link) and all_ok
                except MediaGuruError as exc:
                    _error(exc)
            elif cmd == "/resume":
                try:
                    dry, link = parsed or (False, None)
                    all_ok = _resume_command(mg, link=link or "", dry_run=dry, yes=yes, thread=thread_mode) and all_ok
                except MediaGuruError as exc:
                    _error(exc)
            elif cmd == "/github":
                _refresh_settings(ctx, mg, "common_topics")
                if (gh := _github_args(line.partition(" ")[2])) is None:
                    err.print("[red]usage: /github \\[dry] URI  |  /github \\[dry] trend \\[SUBJECT;SUBJECT...][/red]")
                else:
                    try:
                        all_ok = (
                            _github_command(mg, target=gh[2], trend=gh[1], dry_run=gh[0], yes=yes, thread=thread_mode)
                            and all_ok
                        )
                    except MediaGuruError as exc:
                        _error(exc)
            elif cmd == "/scheduler":
                _refresh_settings(ctx, mg, "scheduler", "common_topics")
                if (sched := _scheduler_args(tokens)) is None:
                    err.print("[red]usage: /scheduler \\[dry] DAYS[/red]")
                else:
                    try:
                        all_ok = (
                            _scheduler_command(mg, days=sched[1], dry_run=sched[0], yes=yes, thread=thread_mode)
                            and all_ok
                        )
                    except MediaGuruError as exc:
                        _error(exc)
            elif cmd == "/common_topic":
                _refresh_settings(ctx, mg, "common_topics")
                try:
                    dry, trend_arg = parsed or (False, None)
                    all_ok = (
                        _common_topic_command(mg, dry_run=dry, yes=yes, thread=thread_mode, trend=trend_arg is not None)
                        and all_ok
                    )
                except MediaGuruError as exc:
                    _error(exc)
            elif cmd == "/thread":
                arg = tokens[0].lower() if tokens else ""
                thread_mode = arg == "on" if arg in {"on", "off"} else not thread_mode
                out.print(f"X drafts are now {'a thread' if thread_mode else 'a single post'}")
            elif cmd == "/image":
                try:
                    _image_command(mg, session, image, line.partition(" ")[2].strip(), last)
                except MediaGuruError as exc:
                    _error(exc)
            else:
                err.print(f"[red]unknown command {escape(cmd)}[/red] (try /help)")
            continue
        if not line:
            continue
        try:
            with out.status("[cyan]thinking...[/cyan]", spinner="dots"):
                reply = asyncio.run(talk.atalk(line))
        except MediaGuruError as exc:
            _error(exc)
            continue
        out.print(Text(reply))
    _exit_for(all_ok)


def _write_command(
    mg: MediaGuru, session: DraftSession, image: _ChatImage, subject: str, *, thread: bool
) -> list[Draft]:
    """``/write SUBJECT``: draft (or revise) the posts, show them and make the image when ``create_image`` is on.

    Raises:
        MediaGuruError: Nothing could be drafted; the previous drafts stay.
    """  # ruff: ignore[docstring-extraneous-exception]
    with out.status("[cyan]drafting...[/cyan]", spinner="dots"):
        drafts = asyncio.run(session.adraft(subject, thread=thread))
    _show_drafts(drafts)
    if mg.settings.create_image and session.image_prompt:
        try:
            image.path, image.alt = _make_image(mg.settings, session.image_prompt)
        except MediaGuruError as exc:
            err.print(f"[yellow]no image: {exc}[/yellow]")
    return drafts


def _read_schedule(path: Path) -> tuple[ScheduleEntry, ...]:
    """The schedule in a JSON file (same format as the ``scheduler`` setting).

    Raises:
        ConfigError: The file cannot be read or does not hold a valid schedule.
    """  # ruff: ignore[docstring-extraneous-exception]
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read the schedule {path}: {exc}") from exc  # noqa: TRY003
    try:
        entries = parse_schedule(text)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc  # noqa: TRY003
    if not entries:
        raise ConfigError(f"{path} lists no posts")  # noqa: TRY003
    return entries


@app.command()
@_guard
def scheduler(
    ctx: typer.Context,
    days: Annotated[
        int, typer.Argument(min=1, max=31, help="How many days to schedule, today included (1 = today only).")
    ],
    *,
    dry_run: DryOpt = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before drafting and saving.")] = False,
    thread: Annotated[bool, typer.Option("--thread", help="Draft the X posts as threads.")] = False,
    input_file: Annotated[
        Path | None,
        typer.Option(
            "--input",
            "-i",
            dir_okay=False,
            help='JSON schedule file, used instead of the `scheduler` setting: [{"hour": "07:00", "post": "/arxiv"}]',
        ),
    ] = None,
) -> None:
    """Draft and save what the `scheduler` setting (or --input FILE) lists, at its hours, for DAYS days, today included.

    Nothing waits: every post is drafted now and saved with its time; `run_scheduler` publishes it when it is due.

    --dry-run saves nothing and only validates. Hours already past today are skipped. Not the `schedule` post queue.
    """
    schedule = _read_schedule(input_file) if input_file else None
    _exit_for(_scheduler_command(_mg(ctx), days=days, dry_run=dry_run, yes=yes, thread=thread, schedule=schedule))


# ---------------------------------------------------------------------- doctor / init

_ICONS = {"ok": "[green]OK[/]", "info": "[blue]INFO[/]", "warn": "[yellow]WARN[/]", "error": "[bold red]ERROR[/]"}


def _show_findings(findings: list[Finding], title: str) -> None:
    """Print the diagnosis table and a one-line verdict."""
    table = Table(title=title, title_justify="left")
    table.add_column("", no_wrap=True)
    table.add_column("Check", style="bold", no_wrap=True)
    table.add_column("Result", overflow="fold")
    for f in findings:
        text = escape(f.detail)
        if f.fix:
            text += f"\n[cyan]fix:[/] {escape(f.fix.label)}"
        elif f.hint:
            text += f"\n[dim]-> {escape(f.hint)}[/]"
        table.add_row(_ICONS[f.level], escape(f.title), text)
    out.print(table)
    errors, warnings = (sum(f.level == lvl for f in findings) for lvl in ("error", "warn"))
    verdict = "[bold red]problems found[/]" if errors else "[yellow]warnings[/]" if warnings else "[green]all good[/]"
    out.print(f"{verdict}: {errors} error(s), {warnings} warning(s)")


@app.command()
@_guard
def doctor(
    ctx: typer.Context,
    *,
    fix: Annotated[bool, typer.Option("--fix", help="Apply every automatic fix without asking.")] = False,
    env_file: Annotated[Path, typer.Option("--env-file", help="dotenv file to cross-check.")] = Path(".env"),
) -> None:
    """Diagnose configuration, credentials, authorization, servers and the optional LLM (--fix repairs)."""
    findings = run_diagnose(ctx.obj["config"], None, env_file, probe_llm)
    if _json(ctx):
        _emit(
            [
                {"level": f.level, "title": f.title, "detail": f.detail, "hint": f.hint, "fixable": f.fix is not None}
                for f in findings
            ]
        )
        _exit_for(not has_errors(findings))
        return
    _show_findings(findings, "mediaguru doctor")
    fixable = [f for f in findings if f.fix]
    interactive = sys.stdin.isatty()
    chosen = [
        f
        for f in fixable
        if fix or (interactive and typer.confirm(f"Fix '{f.title}': {f.fix.label if f.fix else ''}?", default=True))
    ]
    if fixable and not chosen and not interactive:
        out.print("[dim]Run `mediaguru doctor --fix` to apply the automatic fixes.[/]")
    if chosen:
        for f in chosen:
            saved = f.fix.run() if f.fix else None
            out.print(f"[green]fixed {escape(f.title)}[/]" + (f" (backup: {escape(str(saved))})" if saved else ""))
        findings = run_diagnose(ctx.obj["config"], None, env_file, probe_llm)
        _show_findings(findings, "After the fixes")
    _exit_for(not has_errors(findings))


def _ask(label: str, default: str = "") -> str:
    """Ask one question; Enter accepts the default."""
    return str(typer.prompt(label, default=default, show_default=bool(default))).strip()


def _ask_secret(label: str, *, present: bool) -> str:
    """Ask for a secret with hidden input ("" = keep what is there)."""
    note = " (already set, Enter keeps it)" if present else " (hidden, Enter to skip)"
    return str(typer.prompt(label + note, default="", show_default=False, hide_input=True)).strip()


def _ask_platforms(current: tuple[str, ...]) -> list[str]:
    """Ask which platforms to publish to until the answer is valid."""
    while True:
        answer = _ask(f"Platforms to publish to ({', '.join(PLATFORMS)})", ",".join(current))
        names = list(dict.fromkeys(p.strip().lower() for p in answer.split(",") if p.strip()))
        if names and all(n in PLATFORMS for n in names):
            return names
        err.print(f"[red]choose from: {', '.join(PLATFORMS)}[/]")


def _ask_credentials(settings: Settings, names: list[str], stored: dict[str, str]) -> dict[str, str]:
    """Ask for the OAuth app credentials of ``names``; returns only new or changed variables."""
    updates: dict[str, str] = {}
    for name in names:
        out.print(f"\n[bold cyan]{name}[/] register this redirect URI: {escape(settings.redirect_uri(name))}")
        for q in wizard.CREDENTIALS[name]:
            current = stored.get(q.name) or settings.env.get(q.name, "")
            if q.secret:
                value = _ask_secret(f"{q.name} - {q.label}", present=bool(current))
            else:
                value = _ask(f"{q.name} - {q.label}", current)
            if value and value != stored.get(q.name):
                updates[q.name] = value
    return updates


def _clearable(label: str, current: str | None) -> str | None:
    """Ask for an optional value: Enter keeps ``current``, ``-`` (or ``auto``) removes it."""
    answer = _ask(label + " (- removes)", current or "")
    return None if answer in {"-", "auto"} else (answer or current)


def _ask_llm(document: dict[str, Any], settings: Settings) -> None:
    """Ask the ``[llm]`` questions and write the answers into ``document``."""
    probe = None
    try:
        probe = probe_llm()
    except MediaGuruError as exc:
        err.print(f"[yellow]{exc}[/]")
    if probe is None:
        out.print('[dim]pyllmrouter is not installed: pip install "mediaguru[llm]" before using the chat.[/]')
    else:
        usable = ", ".join(s.name for s in probe.chat if s.available) or "none"
        out.print(f"[dim]usable chat providers here: {escape(usable)}[/]")
    while True:
        try:
            languages = wizard.parse_languages(
                _ask("Languages (e.g. pt-BR, en-US; none = one language)", ",".join(settings.languages))
            )
            break
        except ValidationError as exc:
            err.print(f"[red]{escape(str(exc))}[/]")
    while (
        tier := _ask("X account tier (free = 280 characters, pro = 4000, premium = 25000)", settings.x_tier)
    ) not in X_LIMITS:
        err.print(f"[red]choose from: {', '.join(X_LIMITS)}[/]")
    image = typer.confirm("Create an image for the posts?", default=settings.create_image)
    wizard.set_key(document, "llm.languages", list(languages) or None)
    wizard.set_key(document, "llm.x_tier", tier)
    wizard.set_key(document, "llm.image", image)
    wizard.set_key(document, "llm.provider", _clearable("Chat provider (auto = detect)", settings.llm_provider))
    wizard.set_key(document, "llm.model", _clearable("Chat model (Enter = provider default)", settings.llm_model))
    if image or settings.image_provider:
        if probe is not None:
            usable = ", ".join(s.name for s in probe.images if s.available) or "none"
            out.print(f"[dim]usable image providers here: {escape(usable)}[/]")
        wizard.set_key(
            document,
            "llm.image_provider",
            _clearable("Image provider (auto = detect)", settings.image_provider),
        )
        wizard.set_key(
            document,
            "llm.image_model",
            _clearable("Image model (Enter = provider default)", settings.image_model),
        )


def _review(rows: list[tuple[str, str, str]], env_updates: dict[str, str], stored: dict[str, str]) -> None:
    """Show what will change (secrets masked)."""
    table = Table(title="Review", title_justify="left")
    for column in ("Where", "Setting", "Before", "After"):
        table.add_column(column, overflow="fold")
    for key, before, after in rows:
        table.add_row("config", escape(key), escape(before), f"[green]{escape(after)}[/]")
    secrets = {q.name for qs in wizard.CREDENTIALS.values() for q in qs if q.secret}
    for name, value in env_updates.items():
        old = stored.get(name)
        secret = name in secrets
        before = "-" if old is None else (files.mask(old) if secret else old)
        after = files.mask(value) if secret else value
        table.add_row(".env", name, escape(before), f"[green]{escape(after)}[/]")
    out.print(table)


@app.command()
@_guard
def init(
    ctx: typer.Context,
    *,
    env_file: Annotated[Path, typer.Option("--env-file", help="dotenv file that receives the credentials.")] = Path(
        ".env"
    ),
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Ask and show the review, write nothing.")] = False,
) -> None:
    """Guided setup: platforms, credentials (.env) and LLM drafting options (config.toml). Asks before saving."""
    out.print(
        Panel(
            "Answer a few questions; nothing is written until you confirm at the end.\n"
            "Enter keeps the value shown in brackets. Ctrl-C cancels.",
            title="mediaguru init",
            title_align="left",
        )
    )
    try:
        _run_init(ctx, env_file, dry_run=dry_run)
    except (typer.Abort, EOFError, KeyboardInterrupt):
        err.print("\n[yellow]Cancelled. Nothing was saved.[/]")
        raise typer.Exit(1) from None


def _run_init(ctx: typer.Context, env_file: Path, *, dry_run: bool) -> None:  # ruff: ignore[too-many-branches]
    """The wizard of :func:`init`."""
    stored = read_dotenv(env_file)
    env = {**stored, **os.environ}
    target = ctx.obj["config"] or find_config(None, env) or Path("config.toml")
    base, note = wizard.read_document(target)
    if note:
        err.print(f"[yellow]{escape(note)}[/]")
    try:
        settings = Settings.load(target if target.exists() and not note else None, env)
    except ConfigError:
        settings = Settings(env=env)
    document = copy.deepcopy(base)

    names = _ask_platforms(settings.platforms)
    if tuple(names) != PLATFORMS or "platforms" in base:
        wizard.set_key(document, "platforms", names)
    settings = dataclasses.replace(settings, platforms=tuple(names))
    env_updates = _ask_credentials(settings, names, stored)
    if typer.confirm("Set up LLM drafting (mediaguru chat, /draft)?", default=bool(base.get("llm"))):
        _ask_llm(document, settings)

    rows = wizard.change_rows(base, document)
    if not rows and not env_updates:
        out.print("\n[green]Nothing to change: the configuration already matches your answers.[/]")
        return
    out.print()
    _review(rows, env_updates, stored)
    out.print(f"config file : {escape(str(target.resolve()))}", soft_wrap=True)
    if env_updates:
        out.print(f"env file    : {escape(str(env_file.resolve()))}", soft_wrap=True)
        if files.env_file_ignored_by_git(env_file) is False:
            out.print(
                f"[yellow]warning: {env_file.name} is not in .gitignore: never commit secrets (doctor --fix adds it)[/]"  # noqa: E501
            )
    if dry_run:
        out.print("\n[yellow]Dry run: nothing was written.[/]")
        return
    if not typer.confirm("Save these changes?", default=False):
        err.print("[yellow]Cancelled. Nothing was saved.[/]")
        raise typer.Exit(1)
    saved: list[Path] = []
    if rows:
        if target.exists() and (backup := files.backup(target)):
            saved.append(backup)
        try:
            text = files.dump_toml(
                document,
                "mediaguru configuration (written by `mediaguru init`). Comments of the old file are not kept.",
            )
        except TypeError as exc:
            raise ConfigError(f"cannot rewrite {target}: {exc}") from exc  # noqa: TRY003
        files.write_private(target, text)
    if env_updates:
        if backup := files.backup(env_file):
            saved.append(backup)
        existing = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
        files.write_private(env_file, files.merge_env_text(existing, env_updates))
    out.print("\n[bold green]Saved.[/]")
    for path in saved:
        out.print(f"[dim]previous file kept as {escape(str(path))}[/]", soft_wrap=True)
    out.print("Next: [bold]mediaguru doctor[/] to verify, then [bold]mediaguru auth x|linkedin[/].")


# ---------------------------------------------------------------------- auth


def _tunnel_hint(redirect: str) -> str | None:
    """The ``ssh -L`` command that lets a browser elsewhere reach the local callback, or ``None`` if not local."""
    from mediaguru.oauth import LOOPBACK  # noqa: PLC0415

    uri = urlsplit(redirect)
    try:
        port = uri.port or 80
    except ValueError:
        return None
    if uri.scheme != "http" or (uri.hostname or "").lower() not in LOOPBACK:
        return None
    return f"ssh -L {port}:127.0.0.1:{port} USER@THIS_SERVER"


def _on_url_kwargs(settings: Settings, platform: str) -> dict[str, Any]:
    """Callback printing the redirect URI and authorize URL (when ``run_local_auth`` supports it)."""
    redirect = settings.redirect_uri(platform)

    def on_url(url: str) -> None:
        err.print(f"Register this redirect URI in the developer console: {redirect}", soft_wrap=True)
        err.print(f"Authorize at: {url}", soft_wrap=True)
        if tunnel := _tunnel_hint(redirect):
            err.print(
                f"No browser on this machine? Open the URL on another one, connected with: {escape(tunnel)}",
                soft_wrap=True,
            )

    from mediaguru.oauth import run_local_auth  # noqa: PLC0415

    if "on_url" in inspect.signature(run_local_auth).parameters:
        return {"on_url": on_url}
    err.print(f"Register this redirect URI in the developer console: {redirect}", soft_wrap=True)
    return {}


@app.command()
@_guard
def auth(
    ctx: typer.Context,
    platform: Annotated[str, typer.Argument(help="x or linkedin")],
    *,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Only print the URL.")] = False,
) -> None:
    """Authorize an account (OAuth 2.0 in the browser, loopback callback)."""
    if platform not in PLATFORMS:
        raise ValidationError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")  # noqa: TRY003
    from mediaguru.oauth import run_local_auth  # noqa: PLC0415

    mg = _mg(ctx)
    extra = _on_url_kwargs(mg.settings, platform)
    asyncio.run(run_local_auth(mg, platform, open_browser=not no_browser, **extra))
    if _json(ctx):
        _emit({"platform": platform, "authorized": True})
    else:
        out.print(Text(f"{platform} authorized", style="green"))


# ---------------------------------------------------------------------- post / thread / preview


FIT_HINT = "pass --fit to shorten it with the LLM"


def _group_texts(names: tuple[str, ...], texts: dict[str, str]) -> dict[str, list[str]]:
    """Group platforms that receive the same final text (one call, concurrent publishing)."""
    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(texts[n], []).append(n)
    return groups


def _group_by_text(names: tuple[str, ...], text: str, *, markdown: bool) -> dict[str, list[str]]:
    """Group platforms that receive the same final text once ``text`` is formatted for each."""
    return _group_texts(names, {n: _format(text, n, markdown=markdown) for n in names})


def _fit_texts(settings: Settings, texts: dict[str, str]) -> dict[str, str]:
    """``post --fit``: shorten, with the LLM, the platform texts that are over their own limit.

    A text that fits is returned as it was and creates no chat. Typed text is sent as written (no link is moved).
    One note per shortened text goes to stderr, so ``--json`` stdout stays pure. A text the LLM cannot shorten is kept
    as it was (with a note), so the pre-flight rejects it exactly as it does without ``--fit``.
    """
    fitted: dict[str, str] = {}
    for name, text in texts.items():
        fitted[name] = text
        if not is_over(settings, name, text):
            continue
        try:
            fitted[name] = fit_text_sync(settings, text, name)
        except (ValidationError, ConfigError) as exc:
            err.print(Text(f"{name}: could not shorten the text: {exc}", style="yellow"), soft_wrap=True)
            continue
        except Exception as exc:  # noqa: BLE001 - a provider error must not hide the validation error that follows
            logger.debug("unexpected error while fitting the %s post", name, exc_info=True)  # shown with -v only
            err.print(
                Text(f"{name}: could not shorten the text: unexpected error: {exc}", style="yellow"), soft_wrap=True
            )
            continue
        limit = settings.x_limit if name == "x" else LINKEDIN_LIMIT
        err.print(Text(f"{name}: {_length(name, text)} -> {_length(name, fitted[name])}/{limit}"), soft_wrap=True)
    return fitted


@app.command()
@_guard
def post(
    ctx: typer.Context,
    text: Annotated[str | None, typer.Argument(help="Post text.")] = None,
    *,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Read the text from a file.")] = None,
    media: MediaOpt = None,
    alt: AltOpt = None,
    to: ToOpt = None,
    visibility: Annotated[Visibility, typer.Option("--visibility", case_sensitive=False)] = Visibility.PUBLIC,
    markdown: MarkdownOpt = True,
    dry_run: DryOpt = False,
    generate_image: GenImageOpt = None,
    fit: Annotated[bool, typer.Option("--fit", help="Shorten a text that is over the limit with the LLM.")] = False,
) -> None:
    """Publish text (and optional media or a generated image) to X and/or LinkedIn."""
    body = _read_text(text, file)
    mg = _mg(ctx)
    if generate_image and media:
        raise ValidationError("give either --media or --generate-image, not both")
    if generate_image and not dry_run:
        path, generated_alt = _make_image(mg.settings, generate_image)
        media, alt = [path], alt or generated_alt
    names = _names(mg, to)
    texts = {n: _format(body, n, markdown=markdown) for n in names}
    final = _fit_texts(mg.settings, texts) if fit else texts
    groups = _group_texts(names, final)
    kwargs: dict[str, Any] = {"alt": alt, "visibility": visibility}
    for txt, group in groups.items():  # preflight: nothing is sent unless every group validates
        try:
            mg.post(txt, media, to=group, dry_run=True, **kwargs)
        except ValidationError as exc:
            if not fit and any(is_over(mg.settings, n, txt) for n in group):
                raise ValidationError(f"{exc}; {FIT_HINT}") from exc
            raise
    for n in names if fit else ():  # show what is (or, on a dry run, would be) published, once it all validates
        if final[n] != texts[n]:
            if dry_run and not _json(ctx):
                out.print(Text(f"{n}: {final[n]}"), soft_wrap=True)
            elif not dry_run:
                err.print(Text(f"{n}: {final[n]}"), soft_wrap=True)
    results: dict[str, PostResult] = {}
    for txt, group in groups.items():
        rep = mg.post(txt, media, to=group, dry_run=dry_run, **kwargs)
        results.update({r.platform: r for r in rep.results})
    report = Report(tuple(results[n] for n in names if n in results))
    _emit(report.to_dict()) if _json(ctx) else _show_report(report)
    _exit_for(report.ok)


@app.command()
@_guard
def thread(
    ctx: typer.Context,
    text: Annotated[str | None, typer.Argument(help="Long text to split into a thread.")] = None,
    *,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Read the text from a file.")] = None,
    limit: Annotated[int, typer.Option(help="Characters per post.")] = 280,
    markdown: MarkdownOpt = True,
    dry_run: DryOpt = False,
) -> None:
    """Split a long text into a reply chain on X."""
    body = _format(_read_text(text, file), "x", markdown=markdown)
    mg = _mg(ctx)
    reports: list[Report] = mg.thread(body, to=["x"], limit=limit, dry_run=dry_run)
    if _json(ctx):
        _emit({"ok": all(r.ok for r in reports), "posts": [r.to_dict() for r in reports]})
    else:
        for i, rep in enumerate(reports, 1):
            out.print(f"[bold]post {i}/{len(reports)}[/bold]")
            _show_report(rep)
    _exit_for(bool(reports) and all(r.ok for r in reports))


def _length(platform: str, text: str) -> int:
    """Platform-aware length of ``text``."""
    if platform == "x":
        from mediaguru.platforms.x import x_weighted_length

        return x_weighted_length(text)
    return len(text)


@app.command()
@_guard
def preview(
    ctx: typer.Context,
    text: Annotated[str | None, typer.Argument(help="Post text.")] = None,
    *,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Read the text from a file.")] = None,
    media: MediaOpt = None,
    to: ToOpt = None,
    markdown: MarkdownOpt = True,
) -> None:
    """Show the formatted text, length and problems per platform (no network)."""
    body = _read_text(text, file)
    mg = _mg(ctx)
    rows: list[dict[str, Any]] = []
    for name in _names(mg, to):
        formatted = _format(body, name, markdown=markdown)
        problems = mg.platform(name).validate(mg.build_post(formatted, media))
        rows.append(
            {
                "platform": name,
                "text": formatted,
                "length": _length(name, formatted),
                "limit": mg.settings.x_limit if name == "x" else LINKEDIN_LIMIT,
                "problems": problems,
            }
        )
    if _json(ctx):
        _emit(rows)
    else:
        for row in rows:
            unit = " weighted" if row["platform"] == "x" else ""
            out.print(f"[bold]{row['platform']}[/bold]  {row['length']}/{row['limit']}{unit}")
            out.print(Text(row["text"]))
            for p in row["problems"]:
                out.print(Text(f"  problem: {p}", style="red"))
    if any(r["problems"] for r in rows):
        raise typer.Exit(2)


# ---------------------------------------------------------------------- status / delete / history


@app.command()
@_guard
def status(ctx: typer.Context) -> None:
    """Show credentials, authorization and account per platform."""
    mg = _mg(ctx)
    info = mg.status()
    llm = llm_info(mg.settings)
    if _json(ctx):
        _emit({**info, "mediaguru": __version__, "llm": llm})
        return
    table = Table(
        box=box.ROUNDED,
        border_style="cyan",
        header_style="bold magenta",
        title="[bold cyan]Platforms[/bold cyan]",
        title_justify="left",
    )
    for column in ("platform", "credentials", "authorized", "account", "error"):
        table.add_column(column)
    for name, d in info.items():
        account = d.get("account")
        who = str(account.get("name") or account.get("id")) if isinstance(account, dict) else "-"
        error = str(d.get("error") or "")
        table.add_row(
            Text(name, style=f"bold {PLATFORM_STYLE.get(name, 'white')}"),
            _badge(d.get("credentials")),
            _badge(d.get("authorized")),
            Text(who, style="bold green" if who != "-" else "dim"),
            Text(error or "-", style="red" if error else "dim"),
        )
    out.print(table)
    about = Table(
        box=box.ROUNDED,
        border_style="cyan",
        show_header=False,
        title="[bold cyan]Versions and LLM[/bold cyan]",
        title_justify="left",
    )
    about.add_column(style="bold yellow")
    about.add_column()
    about.add_row("mediaguru", Text(__version__, style="bold green"))
    if llm.get("pyllmrouter") is None:
        about.add_row("pyllmrouter", Text('not installed (pip install "mediaguru[llm]")', style="red"))
    else:
        for key in ("pyllmrouter", "provider", "model", "image_provider", "image_model"):
            value = str(llm.get(key))
            style = (
                "red" if value.startswith("(unavailable") else "bold green" if key == "pyllmrouter" else "bright_white"
            )
            about.add_row(key.replace("_", " "), Text(value, style=style))
    out.print(about)


def _badge(value: object) -> Text:
    """A green tick or a red cross with yes/no."""
    return Text("✔ yes", style="bold green") if value else Text("✘ no", style="bold red")


def _yn(value: object) -> str:
    """yes/no."""
    return "yes" if value else "no"


@app.command()
@_guard
def delete(
    ctx: typer.Context,
    platform: Annotated[str, typer.Argument(help="x or linkedin")],
    post_id: Annotated[str, typer.Argument(help="Id from the original post result.")],
) -> None:
    """Delete a post this account published."""
    if platform not in PLATFORMS:
        raise ValidationError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")  # noqa: TRY003
    result = _mg(ctx).delete(platform, post_id)
    _emit(result.to_dict()) if _json(ctx) else _show_report(Report((result,)))
    _exit_for(result.ok)


@app.command()
@_guard
def history(
    ctx: typer.Context,
    n: Annotated[int, typer.Option("-n", help="Number of entries.")] = 20,
) -> None:
    """Show recently published posts (newest first)."""
    entries = _mg(ctx).history.recent(n)
    if _json(ctx):
        _emit(entries)
        return
    table = Table("when", "platform", "status", "id", "text")
    for e in entries:
        when = datetime.fromtimestamp(float(str(e.get("at") or 0))).strftime("%Y-%m-%d %H:%M")
        status_text = Text("ok" if e.get("ok") else "FAILED", style="green" if e.get("ok") else "red")
        table.add_row(when, str(e.get("platform")), status_text, str(e.get("id") or "-"), Text(str(e.get("text", ""))))
    out.print(table)


# ---------------------------------------------------------------------- schedule


def _parse_at(value: str) -> datetime:
    """Parse ``YYYY-MM-DD HH:MM`` (local time, or ISO with offset)."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"cannot parse --at {value!r}; use e.g. '2026-12-25 09:00'") from exc  # noqa: TRY003
    return parsed.astimezone()  # naive -> local zone


def _scheduler(ctx: typer.Context) -> Any:
    """Build the scheduler (lazy import)."""
    from mediaguru.scheduler import Scheduler  # noqa: PLC0415

    return Scheduler(_mg(ctx))


def _job_table(jobs: list[Any]) -> Table:
    """Render jobs."""
    table = Table("id", "when", "status", "platforms", "text")
    for j in jobs:
        when = datetime.fromtimestamp(j.at).strftime("%Y-%m-%d %H:%M")
        table.add_row(j.id, when, j.status, ",".join(j.platforms), Text(j.text[:60]))
    return table


def _job_dict(job: Any) -> dict[str, Any]:
    """JSON view of a job."""
    return dataclasses.asdict(job)


@schedule_app.command("add")
@_guard
def schedule_add(  # noqa: PLR0913
    ctx: typer.Context,
    text: Annotated[str, typer.Argument(help="Post text.")],
    *,
    at: Annotated[str, typer.Option("--at", help="When, e.g. '2026-12-25 09:00' (local time).")],
    media: MediaOpt = None,
    alt: AltOpt = None,
    to: ToOpt = None,
    markdown: MarkdownOpt = True,
) -> None:
    """Queue a post for a later time (one job per distinct platform text)."""
    when = _parse_at(at)
    names = _names(_mg(ctx), to)
    sched = _scheduler(ctx)
    jobs = [
        sched.add(
            txt,
            at=when,
            media=tuple(str(m) for m in media or ()),
            alt=alt,
            platforms=tuple(group),
        )
        for txt, group in _group_by_text(names, text, markdown=markdown).items()
    ]
    if _json(ctx):
        _emit(_job_dict(jobs[0]) if len(jobs) == 1 else [_job_dict(j) for j in jobs])
    else:
        out.print(Text("scheduled " + ", ".join(j.id for j in jobs), style="green"))


@schedule_app.command("list")
@_guard
def schedule_list(ctx: typer.Context, st: Annotated[str | None, typer.Option("--status")] = None) -> None:
    """List queued jobs."""
    jobs = _scheduler(ctx).jobs(st)
    _emit([_job_dict(j) for j in jobs]) if _json(ctx) else out.print(_job_table(jobs))


@schedule_app.command("cancel")
@_guard
def schedule_cancel(ctx: typer.Context, job_id: Annotated[str, typer.Argument()]) -> None:
    """Cancel a pending job."""
    if not _scheduler(ctx).cancel(job_id):
        err.print(Text(f"error: no pending job {job_id}", style="red"))
        raise typer.Exit(1)
    out.print(Text(f"cancelled {job_id}", style="green"))


@schedule_app.command("run")
@_guard
def schedule_run(
    ctx: typer.Context,
    *,
    once: Annotated[bool, typer.Option("--once", help="Post what is due and exit.")] = False,
    interval: Annotated[float, typer.Option(help="Seconds between checks.")] = 30.0,
) -> None:
    """Post due jobs (once, or keep running until Ctrl+C)."""
    sched = _scheduler(ctx)
    if once:
        done = asyncio.run(sched.run_once())
        _emit([_job_dict(j) for j in done]) if _json(ctx) else out.print(_job_table(done))
        _exit_for(all(j.status == "done" for j in done))
        return
    try:
        asyncio.run(sched.run_forever(interval))
    except KeyboardInterrupt:
        out.print("stopped")


# ------------------------------------------------------- scheduled posts (saved on disk)


def _scheduled_store(settings: Settings) -> Any:
    """The on-disk store of scheduled posts (lazy import)."""
    from mediaguru.scheduled_posts import ScheduledStore  # noqa: PLC0415

    return ScheduledStore(settings.data_dir)


@app.command("scheduled_list")
@_guard
def scheduled_list(ctx: typer.Context) -> None:
    """List the saved posts that are waiting, soonest first."""
    store = _scheduled_store(_settings(ctx))
    posts = store.pending()
    _warn_stale(store)
    if _json(ctx):
        _emit([{"id": p.id, "when": p.when.isoformat(), "subject": p.subject, "image": p.has_image} for p in posts])
        return
    if not posts:
        out.print("no scheduled posts")
        return
    out.print(_scheduled_table(posts))


def _scheduled_table(posts: list[Any]) -> Table:
    """A rounded, coloured table of saved posts: overdue times red, upcoming cyan, images green."""
    now = datetime.now()  # noqa: DTZ005 - saved times are naive local times
    table = Table(
        title="Scheduled posts",
        title_style="bold magenta",
        caption=f"{len(posts)} waiting",
        caption_style="dim",
        box=box.ROUNDED,
        border_style="bright_black",
        header_style="bold cyan",
        row_styles=["", "on grey11"],
    )
    table.add_column("When", no_wrap=True)
    table.add_column("Subject", style="bold white", overflow="fold", ratio=1)
    table.add_column("Image", justify="center", no_wrap=True)
    for p in posts:
        style = "bold red" if p.when < now else "cyan"
        image = Text("yes", style="bold green") if p.has_image else Text("no", style="dim")
        table.add_row(Text(f"{p.when:%Y-%m-%d %H:%M}", style=style), Text(p.subject), image)
    return table


def _warn_stale(store: Any) -> None:
    """One warning (stderr) per ``.running`` file a runner left behind (it died or was stopped mid-publish)."""
    for path in store.stale_running():
        err.print(
            Text(
                f"warning: {path} was claimed over an hour ago and never finished (the runner stopped mid-publish?):"
                f" it is not published again; check the account, then delete it, or rename it back to"
                f" {path.stem}.json to retry",
                style="yellow",
            ),
            soft_wrap=True,
        )


def _show_due(results: list[Any]) -> None:
    """Print one line per post a scheduler round tried to publish, then one line per platform that failed."""
    for r in results:
        platforms = ", ".join(dict.fromkeys(d.platform for d in r.post.drafts))
        line = Text("OK" if r.ok else "FAILED", style="green" if r.ok else "red")
        line.append(f"  {r.post.subject}  ({platforms})", style="default")
        if getattr(r, "remaining", ()):
            retry = ", ".join(dict.fromkeys(d.platform for d in r.remaining))
            line.append(f"  will retry {retry} in 10 minutes", style="yellow")
        if r.error:
            line.append(f"  {r.error}", style="red")
        if r.warning:
            line.append(f"  {r.warning}", style="yellow")
        out.print(line, soft_wrap=True)
        for failed in (p for p in r.results if not p.ok):
            out.print(Text(f"    {failed.platform}: {failed.error or 'failed'}", style="red"), soft_wrap=True)


@app.command("run_scheduler")
@_guard
def run_scheduler(
    ctx: typer.Context,
    *,
    once: Annotated[bool, typer.Option("--once", help="Publish the oldest due post and exit.")] = False,
) -> None:
    """Publish the saved posts when their time comes, one per round (once, or keep running until Ctrl+C)."""
    from mediaguru.pipelines.scheduled_runner import CHECK_SECONDS, run_due, run_forever  # noqa: PLC0415

    settings = _settings(ctx)
    mg = _mg(ctx, settings)
    store = _scheduled_store(settings)

    def show(results: list[Any]) -> None:
        _show_due(results)
        _warn_stale(store)

    if once:
        done = asyncio.run(run_due(mg, store))
        show(done)
        _exit_for(all(r.ok for r in done))
        return
    out.print(f"checking every {int(CHECK_SECONDS // 60)} minutes (Ctrl+C stops)")
    try:
        asyncio.run(run_forever(mg, store, interval=CHECK_SECONDS, on_round=show))
    except KeyboardInterrupt:
        out.print("stopped")


class AutoSource(StrEnum):
    """Where ``auto_response`` finds comments (the choices of ``--source``)."""

    MENTIONS = "mentions"
    TIMELINE = "timeline"


def _show_outcome(outcome: Any) -> None:
    """Print one line for a comment ``auto_response`` handled (X and LLM text: plain text, no markup, no controls)."""
    from mediaguru.pipelines.auto_reply import printable as _printable  # noqa: PLC0415

    status = outcome.status
    line = Text(
        f"{status} {_printable(outcome.comment.id)}",
        style={"replied": "green", "skipped": "yellow", "failed": "red"}.get(status, "cyan"),
    )
    if status in {"skipped", "failed"}:
        line.append(f": {_printable(outcome.reason or 'no reason')}")
    elif outcome.reply:
        line.append(f": {_printable(outcome.reply)}", style="default")
    out.print(line, soft_wrap=True)


def _apply_since_id(cursor: Any, cursor_file: Path, since_id: str | None, *, dry: bool) -> None:
    """``--since-id``: move the mentions cursor to it (a dry run only says it is ignored); a rewind is announced."""
    from mediaguru.pipelines.auto_state import write_json_atomic  # noqa: PLC0415

    if since_id is None:
        return
    if dry:
        err.print(
            Text("note: --since-id is ignored with --dry (a dry run writes nothing)", style="yellow"), soft_wrap=True
        )
        return
    stored = cursor.get()
    if stored is not None and int(since_id) < int(stored):
        err.print(
            Text(
                f"note: rewinding the cursor from {stored} to {since_id}:"
                f" comments never recorded after {since_id} will be answered",
                style="yellow",
            ),
            soft_wrap=True,
        )
    write_json_atomic(cursor_file, {"since_id": since_id})


def _run_auto_response(
    mg: MediaGuru, stores: tuple[Any, Any, Any], options: Any, *, once: bool, interval: float
) -> None:
    """Run one ``auto_response`` cycle (``--once``, exit code 1 when a reply failed) or the loop."""
    from mediaguru.pipelines.auto_response import run_cycle, run_forever  # noqa: PLC0415

    state, cursor, users = stores
    if once:
        done = asyncio.run(run_cycle(mg, state, cursor, users, options, on_outcome=_show_outcome))
        _exit_for(not any(o.status == "failed" for o in done))
        return
    out.print(f"checking every {interval / 60:g} minutes (Ctrl+C stops)")
    asyncio.run(run_forever(mg, state, cursor, users, options, on_outcome=_show_outcome))


@app.command("auto_response")
@_guard
def auto_response(
    ctx: typer.Context,
    *,
    source: Annotated[
        AutoSource | None, typer.Option("--source", help="Where comments come from (default: settings).")
    ] = None,
    dry: Annotated[bool, typer.Option("--dry", help="Show the replies only: send and write nothing.")] = False,
    once: Annotated[bool, typer.Option("--once", help="Run one cycle and exit (1 if a reply failed).")] = False,
    max_depth: Annotated[int | None, typer.Option("--max-depth", min=1, help="Most replies per conversation.")] = None,
    since_id: Annotated[
        str | None,
        typer.Option("--since-id", help="Start after this post id (mentions source only; ignored with --dry)."),
    ] = None,
) -> None:
    """Answer the comments on the account's X posts, one reply at a time, unattended (the replies are public)."""
    from mediaguru.pipelines.auto_response import Options, preflight  # noqa: PLC0415
    from mediaguru.pipelines.auto_sources import make_source  # noqa: PLC0415
    from mediaguru.pipelines.auto_state import (  # noqa: PLC0415
        MIN_POST_ID,
        AutoState,
        CursorStore,
        UserCache,
        hold_instance_lock,
        lock_path_for,
    )

    if since_id is not None and not re.fullmatch(r"[0-9]+", since_id):
        raise ValidationError("--since-id must be a post id (digits only)")  # noqa: EM101, TRY003
    if since_id is not None and int(since_id) < MIN_POST_ID:
        raise ValidationError(f"--since-id must be a post id: X ids are at least {MIN_POST_ID}")  # noqa: EM102, TRY003
    settings = _settings(ctx)
    cfg = settings.auto_response
    source_name = source.value if source else cfg.source
    if since_id is not None and source_name != "mentions":
        raise ValidationError("--since-id only applies to --source mentions (it moves the mentions cursor)")  # noqa: EM101, TRY003
    mg = _mg(ctx, settings)
    persist = not dry
    # one process per data folder; a dry run writes nothing, so it needs no lock
    with hold_instance_lock(lock_path_for(settings.data_dir)) if persist else nullcontext():
        state = AutoState.open(settings.data_dir, persist=persist)
        cursor_file = settings.data_dir / "x_mentions_cursor.json"
        cursor = CursorStore(cursor_file, persist=persist)
        users = UserCache(settings.data_dir / "x_users.json", persist=persist)
        options = Options(
            source=make_source(source_name, cfg.posts, preview=dry),
            max_depth=max_depth or cfg.max_depth,
            gap=cfg.gap,
            jitter=cfg.jitter,
            interval=cfg.interval,
            min_followers=cfg.min_followers,
            dry=dry,
        )
        try:
            # a missing LLM or token would otherwise fail every comment: stop here instead
            asyncio.run(preflight(mg, state, options))
            _apply_since_id(cursor, cursor_file, since_id, dry=dry)
            _run_auto_response(mg, (state, cursor, users), options, once=once, interval=cfg.interval)
        except KeyboardInterrupt:
            out.print("stopped")


REVIEW_STYLES = {"ok": "green", "fixed": "cyan", "would fix": "cyan", "unchanged": "yellow", "error": "red"}
REVIEW_ICONS = {"ok": "\u2714", "fixed": "\u2714", "would fix": "\u25cf", "unchanged": "\u25b2", "error": "\u2718"}


class _ReviewProgress:
    """What ``review`` shows on stderr while it works: a spinner for the post being reviewed, then one line for it.

    The spinner is animated on a terminal only (rich prints nothing else for it); the result lines are always printed,
    so a redirected stderr (or ``--json``, whose stdout stays pure JSON) still gets one line per post.
    """

    def __init__(self, *, dry: bool) -> None:
        self.dry = dry
        self._position = ""
        self._began = 0.0
        self._status: Status | None = None

    def start(self, index: int, total: int, post: Any) -> None:
        """Show the spinner for ``post`` (the ``index``-th of ``total``) and start its clock."""
        self.stop()
        self._position = f"[{index}/{total}]"
        self._began = time.monotonic()
        self._status = err.status(Text(f"{self._position} reviewing {post.subject}\u2026"))
        self._status.start()

    def finish(self, result: Any) -> None:
        """Stop the spinner and print the permanent line of ``result`` (its reason on a second, indented line)."""
        self.stop()
        label = "would fix" if self.dry and result.status == "fixed" else result.status
        style = REVIEW_STYLES[label]
        line = Text(f"{self._position} ")
        line.append(f"{REVIEW_ICONS[label]} {label}", style=style)
        line.append(f"  {result.post.subject}")
        for part in (", ".join(result.changes), f"{time.monotonic() - self._began:.1f}s"):
            if part:
                line.append(f" \u00b7 {part}", style="dim")
        err.print(line, soft_wrap=True)
        if result.detail:
            err.print(Text(f"    {result.detail}", style=style), soft_wrap=True)

    def stop(self) -> None:
        """Remove the spinner (safe to call at any time, also twice)."""
        if self._status is not None:
            self._status.stop()
            self._status = None


@app.command("review")
@_guard
def review(
    ctx: typer.Context,
    ids: Annotated[list[str] | None, typer.Argument(help="Post ids (see scheduled_list); default: all.")] = None,
    *,
    dry: Annotated[bool, typer.Option("--dry", help="Report only: write nothing.")] = False,
) -> None:
    """Check the saved posts against the current prompts and limits and fix them in place (the original is kept)."""
    from mediaguru.pipelines.review import review_all  # noqa: PLC0415

    settings = _settings(ctx)
    store = _scheduled_store(settings)
    _warn_stale(store)
    done: list[Any] = []
    progress = _ReviewProgress(dry=dry)

    def finished(result: Any) -> None:
        done.append(result)
        progress.finish(result)

    try:
        results = asyncio.run(
            review_all(settings, store, tuple(ids or ()), dry=dry, on_start=progress.start, on_result=finished)
        )
    except KeyboardInterrupt:
        fixed = sum(r.status == "fixed" for r in done)
        out.print(f"stopped: {len(done)} reviewed, {fixed} {'would fix' if dry else 'fixed'}")
        raise typer.Exit(130) from None
    finally:
        progress.stop()
    if _json(ctx):
        _emit(
            [
                {
                    "id": r.post.id,
                    "when": r.post.when.isoformat(),
                    "subject": r.post.subject,
                    "status": r.status,
                    "applied": r.applied,
                    "changes": list(r.changes),
                    "detail": r.detail,
                    "drafts": [d.to_dict() for d in r.drafts],
                    "previous": [d.to_dict() for d in r.post.drafts],
                }
                for r in results
            ]
        )
    elif not results:
        out.print("no scheduled posts")
    else:
        out.print(_review_table(results, dry=dry))
    _exit_for(all(r.status != "error" for r in results))


def _review_table(results: list[Any], *, dry: bool) -> Table:
    """A rounded, coloured table of review results; with ``dry`` a ``fixed`` result reads ``would fix``."""
    count = Counter(r.status for r in results)
    table = Table(
        title="Reviewed posts",
        title_style="bold magenta",
        caption=(
            f"{len(results)} reviewed \u00b7 {count['fixed']} {'would fix' if dry else 'fixed'}"
            f" \u00b7 {count['unchanged']} unchanged"
            f" \u00b7 {count['error']} errors"
        ),
        caption_style="dim",
        box=box.ROUNDED,
        border_style="bright_black",
        header_style="bold cyan",
        row_styles=["", "on grey11"],
    )
    table.add_column("When", no_wrap=True)
    table.add_column("Subject", style="bold white", overflow="fold", ratio=1)
    table.add_column("Result", no_wrap=True)
    table.add_column("Changes", overflow="fold", ratio=1)
    for r in results:
        label = "would fix" if dry and r.status == "fixed" else r.status
        table.add_row(
            Text(f"{r.post.when:%Y-%m-%d %H:%M}"),
            Text(r.post.subject),
            Text(label, style=REVIEW_STYLES[label]),
            Text("; ".join(part for part in (", ".join(r.changes), r.detail) if part)),
        )
    return table


# ---------------------------------------------------------------------- serve


@app.command()
@_guard
def serve(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help="api, mcp or app (the web chat)")],
    host: Annotated[str | None, typer.Option(help="Bind address (default from config).")] = None,
    port: Annotated[int | None, typer.Option(help="Port (default from config).")] = None,
    show: Annotated[bool, typer.Option("--show", help="Open the server URL in the browser.")] = False,
) -> None:
    """Run the REST API, the MCP server or the web chat (app); needs the matching extra."""
    if kind not in {"api", "mcp", "app"}:
        raise ValidationError(f"unknown server {kind!r}; expected api, mcp or app")
    settings = _settings(ctx)
    settings = dataclasses.replace(settings, host=host or settings.host, port=port or settings.port)
    from mediaguru.server.serve import serve as run_server

    run_server(kind, settings, mg=_mg(ctx, settings), show=show)


# ---------------------------------------------------------------------- config


@config_app.command("show")
@_guard
def config_show(ctx: typer.Context) -> None:
    """Show the effective settings (no secrets), versions, the LLM and image provider/model, and the set env vars."""
    s = _settings(ctx)
    llm = llm_info(s)
    data = {
        "mediaguru": __version__,
        "pyllmrouter": llm.get("pyllmrouter") or 'not installed (pip install "mediaguru[llm]")',
        "llm_provider": llm.get("provider"),
        "llm_model": llm.get("model"),
        "image_provider": llm.get("image_provider"),
        "image_model": llm.get("image_model"),
        "host": s.host,
        "port": s.port,
        "public_url": s.public_url,
        "timeout": s.timeout,
        "max_retries": s.max_retries,
        "data_dir": str(s.data_dir),
        "platforms": list(s.platforms),
        "x_scopes": list(s.x_scopes),
        "linkedin_scopes": list(s.linkedin_scopes),
        "linkedin_version": s.linkedin_version,
        "redirect_uris": {p: s.redirect_uri(p) for p in PLATFORMS},
        "env": {name: bool(s.env.get(name)) for name in SECRET_ENV},
    }
    if _json(ctx):
        _emit(data)
        return
    table = Table("setting", "value", show_header=False)
    for key, value in data.items():
        if key == "env":
            continue
        shown = ", ".join(f"{k}: {v}" for k, v in value.items()) if isinstance(value, dict) else str(value)
        table.add_row(key, Text(shown))
    out.print(table)
    env_table = Table("environment variable", "set")
    for name, is_set in data["env"].items():  # type: ignore[attr-defined]
        env_table.add_row(name, Text("yes" if is_set else "no", style="green" if is_set else "yellow"))
    out.print(env_table)


@config_app.command("init")
@_guard
def config_init(
    path: Annotated[Path, typer.Option("--path", help="Where to write the file.")] = Path("config.toml"),
) -> None:
    """Write a starter ``config.toml`` (never overwrites)."""
    if path.exists():
        raise ConfigError(f"{path} already exists; refusing to overwrite")
    try:
        path.write_text(EXAMPLE_TOML, encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {path}: {exc.strerror or exc}") from exc
    out.print(Text(f"wrote {path}", style="green"))
