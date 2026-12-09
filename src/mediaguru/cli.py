"""Typer command line behind ``mediaguru``.

Exit codes: ``0`` everything succeeded, ``1`` at least one publish/delete failed, ``2`` bad arguments, invalid
post, missing credentials/authorization or bad configuration (rendered as one red line, never a traceback).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import inspect
import json
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, TypeVar

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from mediaguru.client import MediaGuru
from mediaguru.config import LINKEDIN_LIMIT, PLATFORMS, Settings
from mediaguru.drafting import Draft, DraftSession
from mediaguru.errors import ConfigError, MediaGuruError, ValidationError
from mediaguru.models import PostResult, Report, Visibility

F = TypeVar("F", bound=Callable[..., Any])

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
EXAMPLE_TOML = """\
# NO secrets here: X_CLIENT_ID/_SECRET and LINKEDIN_CLIENT_ID/_SECRET are environment variables.
data_dir = "~/.mediaguru"          # tokens.json, queue.json, history.jsonl
platforms = ["x", "linkedin"]      # default targets of `mediaguru post`

[server]
host = "127.0.0.1"
port = 8083
public_url = "http://127.0.0.1:8083"   # redirect URIs become <public_url>/x/auth and <public_url>/linkedin/auth
# media_dir = "~/media"                # MCP image_path must live inside this directory (unset: no confinement)

[http]
timeout = 30
max_retries = 2

[x]
scopes = ["tweet.read", "tweet.write", "users.read", "media", "offline.access"]

[linkedin]
version = "202611"                 # Linkedin-Version header (YYYYMM)
scopes = ["openid", "profile", "w_member_social"]

[llm]                              # `mediaguru chat`, POST /draft, MCP draft_post (pip install "mediaguru[llm]")
# provider = "claude-agent-login"  # pyllmrouter provider; unset: auto-detect
# model = ""                       # unset: the provider's default
languages = ["pt-BR", "en-US"]     # one post per language and platform; the first is the primary language
# linkedin_prompt = "..."          # style instructions (the 3000-character limit is always enforced)
# x_prompt = "..."                 # style instructions
x_tier = "free"                    # "free" (280 characters) or "premium" (25000)
image = false                      # reserved: create a post image (not used yet)
"""

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Publish to X and LinkedIn: post, thread, schedule, serve.",
)
schedule_app = typer.Typer(no_args_is_help=True, help="Queue posts for later.")
config_app = typer.Typer(no_args_is_help=True, help="Inspect or create the configuration.")
app.add_typer(schedule_app, name="schedule")
app.add_typer(config_app, name="config")

ToOpt = Annotated[list[str] | None, typer.Option("--to", "-t", help="Platform(s): x, linkedin. Default: configured.")]
MediaOpt = Annotated[list[Path] | None, typer.Option("--media", "-m", help="Image/video file; repeatable.")]
AltOpt = Annotated[str | None, typer.Option("--alt", help="Alt text for the media.")]
DryOpt = Annotated[bool, typer.Option("--dry-run", help="Validate only; send nothing.")]
MarkdownOpt = Annotated[bool, typer.Option("--markdown/--plain", help="Convert Markdown per platform.")]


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


@app.callback()
def root(
    ctx: typer.Context,
    *,
    json_out: Annotated[bool, typer.Option("--json", help="Machine readable output.")] = False,
    config: Annotated[Path | None, typer.Option("--config", help="Config file (default: auto-detect).")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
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
        raise ValidationError("give the text as an argument or with --file (not both)")
    if file is None:
        return str(text)
    try:
        return file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"cannot read {file}: {exc.strerror or exc}") from exc


def _format(text: str, platform: str, *, markdown: bool) -> str:
    """Markdown -> platform text (lazy import)."""
    if not markdown:
        return text
    from mediaguru.markup import format_text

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


def _exit_for(ok: bool) -> None:
    """Exit 1 when something failed."""
    if not ok:
        raise typer.Exit(1)


# ---------------------------------------------------------------------- chat

CHAT_HELP = """Describe the post you want (e.g. "create a post about market risk management") and the LLM
drafts one post per platform and language. Keep talking to refine them ("make the X one shorter").
  /post [x|linkedin] [lang ...]   publish the drafts (all, or only those matching the filters) after confirmation
  /dry  [x|linkedin] [lang ...]   validate against the platforms, send nothing
  /help                           this text
  /quit                           leave"""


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
        title = " | ".join(x for x in (d.platform, d.language, f"{d.length}/{d.limit}") if x)
        body = Text(d.text)
        for problem in d.problems:
            body.append(f"\n! {problem}", style="red")
        out.print(Panel(body, title=title, title_align="left", border_style="green" if d.ok else "red"))


def _publish_drafts(mg: MediaGuru, drafts: list[Draft], tokens: list[str], *, dry_run: bool, yes: bool) -> bool:
    """Publish (or validate) the selected drafts, one post each; True when nothing failed."""
    if not drafts:
        out.print("[yellow]nothing drafted yet: describe the post first[/yellow]")
        return True
    chosen = _select(drafts, tokens)
    if not chosen:
        out.print("[yellow]no draft matches " + " ".join(tokens) + "[/yellow]")
        return True
    if blocked := [d for d in chosen if not d.ok]:
        for d in blocked:
            err.print(f"[red]{d.platform} {d.language or ''}: {'; '.join(d.problems)}[/red]")
        err.print("[red]nothing sent: ask the LLM to shorten those posts first[/red]")
        return True
    li = sum(d.platform == "linkedin" for d in chosen)
    if not (dry_run or yes):
        try:
            if not typer.confirm(f"Publish {len(chosen)} posts ({li} LinkedIn, {len(chosen) - li} X)?"):
                return True
        except typer.Abort:
            return True
    ok = True
    for d in chosen:
        report = mg.post(d.text, to=[d.platform], dry_run=dry_run)
        for r in report.results:
            ok = ok and r.ok
            mark = "[green]ok[/green]" if r.ok else "[red]FAILED[/red]"
            out.print(f"{mark} {r.platform} {d.language or ''} {'dry-run' if r.dry_run else r.url or r.error or ''}")
    return ok


@app.command()
@_guard
def chat(
    ctx: typer.Context,
    *,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before /post.")] = False,
) -> None:
    """Chat with an LLM that drafts posts (LinkedIn + X, per configured language) and publishes them on request."""
    mg = _mg(ctx)
    session = DraftSession(mg.settings)
    drafts: list[Draft] = []
    all_ok = True
    out.print("[bold]mediaguru chat[/bold]: describe a post, /help for commands, /quit to leave.")
    while True:
        try:
            line = typer.prompt("you", prompt_suffix=" > ").strip()
        except typer.Abort:
            break
        if line.startswith("/"):
            cmd, *tokens = line.split()
            if cmd in {"/quit", "/exit"}:
                break
            if cmd == "/help":
                out.print(CHAT_HELP, markup=False, highlight=False)
            elif cmd in {"/post", "/dry"}:
                all_ok = _publish_drafts(mg, drafts, tokens, dry_run=cmd == "/dry", yes=yes) and all_ok
            else:
                err.print(f"[red]unknown command {cmd}[/red] (try /help)")
            continue
        try:
            drafts = asyncio.run(session.adraft(line))
        except MediaGuruError as exc:
            err.print(f"[red]{exc}[/red]")
            continue
        _show_drafts(drafts)
    _exit_for(all_ok)


# ---------------------------------------------------------------------- auth


def _on_url_kwargs(settings: Settings, platform: str) -> dict[str, Any]:
    """Callback printing the redirect URI and authorize URL (when ``run_local_auth`` supports it)."""
    redirect = settings.redirect_uri(platform)

    def on_url(url: str) -> None:
        err.print(f"Register this redirect URI in the developer console: {redirect}", soft_wrap=True)
        err.print(f"Authorize at: {url}", soft_wrap=True)

    from mediaguru.oauth import run_local_auth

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
        raise ValidationError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")
    from mediaguru.oauth import run_local_auth

    mg = _mg(ctx)
    extra = _on_url_kwargs(mg.settings, platform)
    asyncio.run(run_local_auth(mg, platform, open_browser=not no_browser, **extra))
    if _json(ctx):
        _emit({"platform": platform, "authorized": True})
    else:
        out.print(Text(f"{platform} authorized", style="green"))


# ---------------------------------------------------------------------- post / thread / preview


def _group_by_text(names: tuple[str, ...], text: str, *, markdown: bool) -> dict[str, list[str]]:
    """Group platforms that receive the same final text (one call, concurrent publishing)."""
    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(_format(text, n, markdown=markdown), []).append(n)
    return groups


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
) -> None:
    """Publish text (and optional media) to X and/or LinkedIn."""
    body = _read_text(text, file)
    mg = _mg(ctx)
    names = _names(mg, to)
    groups = _group_by_text(names, body, markdown=markdown)
    kwargs: dict[str, Any] = {"alt": alt, "visibility": visibility}
    for txt, group in groups.items():  # preflight: nothing is sent unless every group validates
        mg.post(txt, media, to=group, dry_run=True, **kwargs)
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
    info = _mg(ctx).status()
    if _json(ctx):
        _emit(info)
        return
    table = Table("platform", "credentials", "authorized", "account", "error")
    for name, d in info.items():
        account = d.get("account")
        who = str(account.get("name") or account.get("id")) if isinstance(account, dict) else "-"
        table.add_row(name, _yn(d.get("credentials")), _yn(d.get("authorized")), who, Text(str(d.get("error") or "-")))
    out.print(table)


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
        raise ValidationError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")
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
        raise ValidationError(f"cannot parse --at {value!r}; use e.g. '2026-12-25 09:00'") from exc
    return parsed.astimezone()  # naive -> local zone


def _scheduler(ctx: typer.Context) -> Any:
    """Build the scheduler (lazy import)."""
    from mediaguru.scheduler import Scheduler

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
def schedule_add(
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


# ---------------------------------------------------------------------- serve


@app.command()
@_guard
def serve(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help="api or mcp")],
    host: Annotated[str | None, typer.Option(help="Bind address (default from config).")] = None,
    port: Annotated[int | None, typer.Option(help="Port (default from config).")] = None,
) -> None:
    """Run the REST API or MCP server (needs the matching extra)."""
    if kind not in {"api", "mcp"}:
        raise ValidationError(f"unknown server {kind!r}; expected api or mcp")
    settings = _settings(ctx)
    settings = dataclasses.replace(settings, host=host or settings.host, port=port or settings.port)
    from mediaguru.server.serve import serve as run_server

    run_server(kind, settings, mg=_mg(ctx, settings))


# ---------------------------------------------------------------------- config


@config_app.command("show")
@_guard
def config_show(ctx: typer.Context) -> None:
    """Show the effective settings (no secrets) and which environment variables are set."""
    s = _settings(ctx)
    data = {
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
    path: Annotated[Path, typer.Option("--path", help="Where to write the file.")] = Path("mediaguru.toml"),
) -> None:
    """Write a starter ``mediaguru.toml`` (never overwrites)."""
    if path.exists():
        raise ConfigError(f"{path} already exists; refusing to overwrite")
    try:
        path.write_text(EXAMPLE_TOML, encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {path}: {exc.strerror or exc}") from exc
    out.print(Text(f"wrote {path}", style="green"))
