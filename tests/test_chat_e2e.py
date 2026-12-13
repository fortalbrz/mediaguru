"""End-to-end tests of ``mediaguru chat`` and ``mediaguru scheduler`` with the REAL pipelines.

``tests/test_cli.py`` drives the chat with ``Fake*`` stand-ins for the pipelines. Here only the outside world is
faked, so a wiring bug between the chat layer and the pipelines (``ArxivResumePost``, ``LinkResumePost``,
``CommonTopicPost``, ``SchedulerPost``, ``DraftSession``, ``publish_drafts``) shows up:

* the configuration is a real ``config.toml`` in ``tmp_path`` (``MEDIAGURU_CONFIG``), loaded by ``Settings.load``;
* the LLM is :class:`FakeLLM`, which answers by the kind of the system prompt (author, reviewer, arXiv selection,
  summaries) and is wired in wherever ``default_chat`` is bound (``pyllmrouter.create_chat`` itself raises);
* the web is :class:`FakeWeb`, an ``httpx.MockTransport`` with the arXiv API, PDFs, pages, Google Drive and X oEmbed;
* the platforms are :class:`StubMG`, which records every ``post``/``thread`` call (dry-run pre-flights included);
* the scheduler gets a :class:`FakeClock` (it never waits: it saves the posts under ``<data_dir>/scheduled``).

Nothing here touches the network or sleeps.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from mediaguru import cli
from mediaguru.config import Settings
from mediaguru.drafting import Draft
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.models import PostResult, Report
from mediaguru.pipelines import (
    github as _github,  # noqa: F401  (bound before any test patches link_resume)
    scheduler as scheduler_module,
)
from mediaguru.pipelines.arxiv import ArxivResumePost, Blacklist
from mediaguru.pipelines.common_topic import CommonTopicPost
from mediaguru.pipelines.link_resume import LinkResumePost
from mediaguru.pipelines.scheduled_runner import run_due
from mediaguru.scheduled_posts import SavedPost, ScheduledStore
from tests.pipelines.test_arxiv import entry, feed, minimal_pdf

runner = CliRunner(env={"COLUMNS": "200"})

TAGS = "#quant #ai"  # the hashtags the fake model ends every post with
SCHEDULE = '[{"hour":"07:00","post":"/common_topic"},{"hour":"19:00","post":"/arxiv"}]'
START = datetime(2026, 12, 10, 6, 0)  # the fake "now": before every hour of SCHEDULE
ARXIV_IDS = ("2612.00003", "2612.00002", "2612.00001")  # newest first, like the arXiv API
FIRST, SECOND, THIRD = ARXIV_IDS
PDF_LINK = "https://arxiv.org/pdf/{}"
ABS_LINK = "https://arxiv.org/abs/{}"
DRIVE_ID = "1AbCdEfGhIjKlMnOp"
DRIVE_VIEW = f"https://drive.google.com/file/d/{DRIVE_ID}/view?usp=sharing"
PAGE_URL = "https://example.com/articles/rates"
PDF_URL = "https://example.com/files/report.pdf"
HTML_URL = "https://example.com/page.html"
SHORT_URL = "https://example.com/short"
READ_URL = "https://example.com/read"
WIKI_URL = "https://en.wikipedia.org/wiki/Sharpe_ratio_(finance)"
GONE_URL = "https://example.com/gone"
OCTET_URL = "https://example.com/files/data.bin"
EMPTY_URL = "https://example.com/js-only"
BINARY_URL = "https://example.com/files/blob.bin"
TEXT_URL = "https://example.com/notes.txt"
VIRUS_URL = "https://drive.google.com/file/d/ScanWarning12345/view"
X_URL = "https://x.com/jane/status/1234567890"
DEAD_X_URL = "https://x.com/gone/status/999"
WORD = "Momentum crash risk in equity factors. "


# ============================================================================================ the configuration


def write_config(  # noqa: PLR0913
    root: Path,
    *,
    languages: tuple[str, ...] | None = ("pt-BR", "en-US"),
    topics: str | None = "market risk",
    scheduler: str | None = SCHEDULE,
    proofreader: bool = False,
    tier: str = "pro",
    summary_chars: int = 500,
    platforms: tuple[str, ...] | None = None,
) -> Path:
    """Write ``config.toml`` (top-level keys before the tables) and return its path."""
    lines = [f'data_dir = "{(root / "data").as_posix()}"']
    if scheduler is not None:
        lines.append(f"scheduler = '''{scheduler}'''")
    if platforms is not None:
        lines.append(f"platforms = {json.dumps(list(platforms))}")
    lines += ["", "[http]", "max_retries = 0", "", "[llm]", f'x_tier = "{tier}"']
    lines.append(f"proofreader = {str(proofreader).lower()}")
    if languages:
        lines.append(f"languages = {json.dumps(list(languages))}")
    if topics is not None:
        lines.append(f'common_topics = "{topics}"')
    lines += ["", "[arxiv]", f"summary_chars = {summary_chars}"]
    path = root / "config.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ================================================================================================== the fake LLM

_MARKER = re.compile(r"===(LINKEDIN|X|IMAGE)(?::([A-Za-z]{2,3}(?:-[A-Za-z]{2})?))?===")
_LINK_ASKED = re.compile(r"MUST include this link: (\S+) and no other link")
_TOPIC_ASKED = re.compile(r"about this topic: (.+?)\. Give a clear")


def text_of(length: int) -> str:
    """Plain text of exactly ``length`` characters (no link, no parenthesis)."""
    return (WORD * (length // len(WORD) + 1))[: length - 1] + "."


@dataclass
class FakeChat:
    """One chat of the fake model; the system prompt decides how it answers."""

    llm: FakeLLM
    system: str = ""
    kind: str = ""
    prompts: list[str] = field(default_factory=list)
    link: str | None = None  # the link the first author prompt asked for (a revision prompt does not repeat it)
    topic: str | None = None

    def set_system_message(self, text: str, /) -> None:
        self.system = text
        starts = {
            "You write social media posts": "author",
            "You are the assistant of mediaguru": "talk",
            "You are the research lead": "select",
            "You are a quantitative researcher on a trading desk writing a briefing": "arxiv_summary",
            "You write a faithful summary": "page_summary",
            "You are a research assistant": "research",
            "You shorten a": "fit",  # the shared fit step (mediaguru.fitting)
        }
        self.kind = next((k for s, k in starts.items() if text.startswith(s)), "")
        if "Do NOT rewrite the post" in text:
            self.kind = "reviewer"
        assert self.kind, f"unexpected system prompt: {text[:80]!r}"

    async def achat(self, prompt: str, /) -> str:
        self.prompts.append(prompt)
        self.llm.log.append((self.kind, prompt))
        if error := self.llm.errors.get(self.kind):
            raise error
        return getattr(self, f"_{self.kind}")(prompt)

    def _talk(self, prompt: str) -> str:  # noqa: ARG002
        return "Hello! How can I help?"

    def _fit(self, prompt: str) -> str:  # noqa: ARG002  (answers far too long, so a post that cannot fit stays refused)
        return "too long " * 500

    def _research(self, prompt: str) -> str:  # noqa: ARG002  (the web search of ``/common_topic trend``)
        return "Rates repricing\nThe curve steepened 20bp this week."

    # -- author ---------------------------------------------------------------------------------------------------

    def _author(self, prompt: str) -> str:
        llm = self.llm
        revised = prompt.startswith("An adversarial reviewer")
        if not (revised or prompt.startswith("These posts are over")):
            llm.instructions.append(prompt.split("\n\nReply with exactly these blocks:", maxsplit=1)[0])
            if m := _LINK_ASKED.search(prompt):
                self.link = m.group(1)
            if m := _TOPIC_ASKED.search(prompt):
                self.topic = m.group(1)
        tail = prompt.rsplit("Reply with exactly these blocks:", 1)[-1]
        thread = "is a THREAD" in tail
        subject = self.topic or ("the source" if self.link else llm.instructions[-1].splitlines()[0][:40])
        link = None if revised and llm.revision_drops_link else self.link
        shortening = prompt.startswith("These posts are over")
        pad = " " + "padding " * (llm.pad // 8) if llm.pad and not (shortening and not llm.pad_stays) else ""
        blocks = []
        for n, (platform, lang) in enumerate(_MARKER.findall(tail), 1):
            marker = f"==={platform}{f':{lang}' if lang else ''}==="
            if platform == "IMAGE":
                blocks.append(f"{marker}\nA calm sea at dawn")
                continue
            label = f"{platform.lower()} {lang or 'single'}"
            head = f"{'Revised ' if revised else ''}Post {n} ({label}) about {subject}"
            body = self._thread(head, link) if thread and platform == "X" else self._post(head, link)
            blocks.append(f"{marker}\n{body}{pad if platform == 'X' else ''}")
        return "\n\n".join(blocks)

    def _post(self, head: str, link: str | None) -> str:
        style = self.llm.link_style
        if link is None or style == "omitted":
            text = f"{head}. Worth a read. {TAGS}"
        else:
            text = self._styled(head, link, style)
        if extra := self.llm.extra_link:
            before, _, after = text.rpartition(TAGS)
            text = f"{before}{extra} {TAGS}{after}"
        return text

    @staticmethod
    def _styled(head: str, link: str, style: str) -> str:
        return {
            "middle": f"{head}. Read {link} for the details. {TAGS}",
            "after_tags": f"{head}. Worth a read. {TAGS} {link}",
            "twice": f"{head}. {link} Worth a read, again {link} {TAGS}",
            "shortened": f"{head}. Read {link.split('?', maxsplit=1)[0]} now. {TAGS}",
            "markdown": f"{head}. Read [the source]({link}). {TAGS}",
            "start": f"{link} {head}. Worth a read. {TAGS}",
            "parens": f"{head}. Read it ({link}). {TAGS}",
        }[style]

    def _thread(self, head: str, link: str | None) -> str:
        where = self.llm.thread_link
        first, second, third = (f"1/ {head}.", "2/ The main point, in one line.", f"3/ The takeaway. {TAGS}")
        if link and where == "first":
            first += f" {link}"
        elif link and where == "second":
            second += f" {link}"
        elif link and where == "last":
            third = f"3/ The takeaway. {link} {TAGS}"
        return f"{first}\n---\n{second}\n---\n{third}"

    # -- reviewer -------------------------------------------------------------------------------------------------

    def _reviewer(self, prompt: str) -> str:
        self.llm.reviewed.append(prompt)
        return self.llm.findings or "NO ISSUES"

    # -- arXiv selection ------------------------------------------------------------------------------------------

    def _select(self, prompt: str) -> str:
        if self.llm.select_text is not None:
            self.llm.selections += 1
            return self.llm.select_text
        ids = re.findall(r"^\d+\. ID: (\S+)", prompt, re.MULTILINE)
        if ids:
            self.llm.menus.append(ids)
        pick = ids[min(self.llm.pick, len(ids) - 1)] if ids else "none"
        return f"ID: {pick}\nREASON: Directly usable on a trading desk."

    # -- summaries ------------------------------------------------------------------------------------------------

    def _arxiv_summary(self, prompt: str) -> str:
        self.llm.summaries.append(prompt)
        if self.llm.bad_first_summary and len(self.prompts) == 1:
            return text_of(60)
        return text_of(int(re.search(r"about (\d+) characters", prompt).group(1)))  # type: ignore[union-attr]

    def _page_summary(self, prompt: str) -> str:
        self.llm.summaries.append(prompt)
        if m := re.search(r"in about (\d+) characters", prompt):
            return text_of(int(m.group(1)))
        return "A short, faithful summary of the document."


class FakeLLM:
    """A chat factory that answers by prompt kind, and records what it was asked."""

    def __init__(self) -> None:
        self.chats: list[FakeChat] = []
        self.log: list[tuple[str, str]] = []  # (kind, prompt) in order
        self.instructions: list[str] = []  # the author's first turns (what the user, or a pipeline, asked)
        self.menus: list[list[str]] = []  # the arXiv ids offered to the selector
        self.summaries: list[str] = []
        self.reviewed: list[str] = []
        self.errors: dict[str, Exception] = {}  # kind -> raised by ``achat``
        self.findings: str | None = None  # the reviewer's critique (None: "NO ISSUES")
        self.link_style = "middle"
        self.thread_link = "first"
        self.revision_drops_link = False
        self.pick = 0  # index of the paper the selector chooses in the menu
        self.select_text: str | None = None  # a fixed (maybe unusable) answer of the selector
        self.selections = 0
        self.bad_first_summary = False  # the first arXiv summary is far too short (the pipeline asks for a rewrite)
        self.extra_link: str | None = None  # a link the model adds to every single post
        self.pad = 0  # characters of padding added to every X post
        self.pad_stays = True  # False: the "shorten" request gets unpadded posts

    def __call__(self, settings: object) -> FakeChat:
        assert isinstance(settings, Settings)
        chat = FakeChat(self)
        self.chats.append(chat)
        return chat

    def of(self, kind: str) -> list[FakeChat]:
        """The chats of one kind, in creation order."""
        return [c for c in self.chats if c.kind == kind]


# ================================================================================================== the fake web


def pdf_for(title: str, repeat: int = 40) -> bytes:
    """A PDF (>= 500 characters of text, no parentheses) whose text starts with ``title``."""
    return minimal_pdf(f"{title}. " + "Body text about markets and risk, with evidence. " * repeat)


def html_page(title: str, paragraphs: int = 12) -> bytes:
    body = "".join(
        f"<p>Paragraph {i}: rates stay higher for longer and desks hedge convexity.</p>" for i in range(paragraphs)
    )
    return f"<html><head><title>{title}</title></head><body><h1>{title}</h1>{body}</body></html>".encode()


def tweet_json(text: str, author: str = "Jane") -> bytes:
    markup = (
        f'<blockquote class="twitter-tweet"><p lang="en" dir="ltr">{text} <a href="https://t.co/abc">pic.twitter.com/abc</a></p>'
        f'&mdash; {author} (@jane) <a href="https://twitter.com/jane/status/1">December 1, 2026</a></blockquote>'
    )
    return json.dumps({"html": markup, "author_name": author}).encode()


class FakeWeb:
    """The outside world as an ``httpx.MockTransport``: arXiv API and PDFs, pages, Drive and X oEmbed."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.papers: list[str] = list(ARXIV_IDS)
        self.routes: dict[str, tuple[int, str, bytes]] = {}
        self.tweets: dict[str, tuple[int, bytes]] = {}
        self.api_status = 200
        self.add(PAGE_URL, html_page("Rates outlook"), "text/html; charset=utf-8")
        self.add(PDF_URL, pdf_for("Quarterly risk report"), "application/pdf")
        self.add(HTML_URL, html_page("Not a pdf"), "text/html")
        self.add(
            SHORT_URL,
            b"<html><head><title>Short</title></head><body><p>Rates are up again this quarter, so every desk should "
            b"hedge convexity before the next central bank meeting.</p></body></html>",
            "text/html",
        )
        self.add(READ_URL, html_page("Read me"), "text/html")
        self.add(WIKI_URL, html_page("Sharpe ratio"), "text/html")
        self.add(GONE_URL, b"", "text/html", status=404)
        self.add(OCTET_URL, bytes(range(256)) * 4, "application/octet-stream")
        self.add(
            EMPTY_URL,
            b"<html><head><title>App</title><script>var a=1;</script></head><body><div id=root></div></body></html>",
            "text/html",
        )
        self.add(BINARY_URL, bytes(range(256)) * 4, "text/plain")
        self.add(
            TEXT_URL,
            ("Plain notes about volatility targeting and drawdowns. " * 10).encode(),
            "text/plain; charset=utf-8",
        )
        self.add(
            "https://drive.google.com/uc?export=download&id=ScanWarning12345",
            b"<html><body><p>Google Drive can't scan this file for viruses. "
            b"The file is too large. Download anyway?</p></body></html>",
            "text/html",
        )
        self.add("https://drive.google.com/uc", pdf_for("Drive risk report"), "application/pdf")
        self.tweets[X_URL] = (200, tweet_json("Rates will stay higher for longer, so desks should hedge convexity."))
        self.tweets[DEAD_X_URL] = (404, b"")

    def add(self, url: str, body: bytes, content_type: str = "text/html", status: int = 200) -> None:
        self.routes[url] = (status, content_type, body)

    def client(self) -> httpx.AsyncClient:
        """A fresh client (the pipelines close the one they are given back)."""
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), follow_redirects=True)

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, host = str(request.url), request.url.host
        if host == "export.arxiv.org":
            return self._api(request)
        if host == "publish.twitter.com":
            status, body = self.tweets.get(request.url.params.get("url", ""), (404, b""))
            return httpx.Response(status, content=body, headers={"content-type": "application/json"})
        if match := re.fullmatch(r"https://arxiv\.org/pdf/(.+)", url):
            return httpx.Response(
                200,
                content=pdf_for(f"Paper {match.group(1)} on factor momentum"),
                headers={"content-type": "application/pdf"},
            )
        route = self.routes.get(url) or self.routes.get(url.split("?", maxsplit=1)[0])
        status, content_type, body = route or (-1, "", b"")
        assert status != -1, f"unexpected request {request.method} {url}"
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    def _api(self, request: httpx.Request) -> httpx.Response:
        if self.api_status != 200:
            return httpx.Response(self.api_status, content=b"down")
        params = request.url.params
        if "id_list" in params:
            wanted = [i for i in self.papers if i == params["id_list"]]
        else:
            wanted = self.papers if int(params.get("start", "0")) == 0 else []
        entries = [entry(i, title=f"Paper {i} on factor momentum", abstract=f"Abstract of {i}.") for i in wanted]
        return httpx.Response(200, content=feed(*entries), headers={"content-type": "application/atom+xml"})


# ==================================================================================================== the platforms


@dataclass(frozen=True)
class Call:
    """One publish call: ``post`` (one post) or ``thread`` (a reply chain), real or dry-run."""

    kind: str
    platform: str
    text: str
    parts: tuple[str, ...]
    dry_run: bool
    at: datetime
    media: Any = None


class StubMG:
    """What the CLI and the pipelines use of ``MediaGuru``: ``settings`` and the sync/async post methods."""

    def __init__(self, clock: FakeClock) -> None:
        self.settings: Settings = Settings(env={})
        self.clock = clock
        self.calls: list[Call] = []
        self.fail: set[str] = set()  # platforms whose real sends answer ok=False

    # -- what the tests read --------------------------------------------------------------------------------------

    @property
    def sent(self) -> list[Call]:
        """The real sends, in order (the dry-run pre-flights are not here)."""
        return [c for c in self.calls if not c.dry_run]

    @property
    def dry(self) -> list[Call]:
        return [c for c in self.calls if c.dry_run]

    def texts(self, platform: str | None = None) -> list[str]:
        """Text of the real sends (a thread: its last tweet), optionally for one platform."""
        return [c.parts[-1] if c.parts else c.text for c in self.sent if platform in {None, c.platform}]

    # -- the MediaGuru surface ------------------------------------------------------------------------------------

    def _result(self, platform: str, *, dry_run: bool, n: int) -> PostResult:
        ok = dry_run or platform not in self.fail
        return PostResult(
            platform,
            ok=ok,
            id=str(n) if ok else None,
            url=None if dry_run or not ok else f"https://{platform}.test/{n}",
            error=None if ok else "platform said no",
            dry_run=dry_run,
        )

    def post(self, text: str, media: Any = None, *, to: list[str], dry_run: bool = False, **_: Any) -> Report:
        self.calls.append(Call("post", to[0], text, (), dry_run, self.clock.current, media))
        return Report((self._result(to[0], dry_run=dry_run, n=len(self.calls)),))

    def post_thread(self, parts: tuple[str, ...], *, dry_run: bool = False) -> list[Report]:
        self.calls.append(Call("thread", "x", "\n---\n".join(parts), tuple(parts), dry_run, self.clock.current))
        if "x" in self.fail and not dry_run:
            return [Report((self._result("x", dry_run=False, n=1),))]
        return [Report((self._result("x", dry_run=dry_run, n=i),)) for i, _ in enumerate(parts, 1)]

    async def apost(self, text: str, *, to: list[str], dry_run: bool = False) -> Report:
        return self.post(text, to=to, dry_run=dry_run)

    async def apost_thread(self, parts: tuple[str, ...], *, dry_run: bool = False) -> list[Report]:
        return self.post_thread(parts, dry_run=dry_run)


# ========================================================================================== the clock and the bench


class FakeClock:
    """``now`` for the scheduler: a moment the test sets (nothing waits, so it never moves by itself)."""

    def __init__(self, start: datetime = START) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current


class Bench:
    """Everything one test needs: the fakes, a configuration, and ``chat`` / ``invoke`` to run the CLI."""  # noqa: E501

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.llm, self.web, self.clock = FakeLLM(), FakeWeb(), FakeClock()
        self.mg = StubMG(self.clock)
        self.made = 0  # how many clients the CLI built
        self.config = self.configure()
        monkeypatch.setenv("MEDIAGURU_CONFIG", str(self.config))
        monkeypatch.setenv("MEDIAGURU_HOME", str(root))
        monkeypatch.setattr(cli, "MediaGuru", self._make_mg)
        for module in ("mediaguru.drafting", "mediaguru.pipelines.arxiv", "mediaguru.pipelines.common_topic"):  # noqa: E501
            monkeypatch.setattr(f"{module}.default_chat", self.llm)
        monkeypatch.setattr("mediaguru.pipelines.link_resume.default_chat", self.llm)

        def no_real_llm(*_: object, **__: object) -> None:
            raise AssertionError("a pipeline reached pyllmrouter instead of the fake LLM")  # noqa: TRY003

        monkeypatch.setattr("pyllmrouter.create_chat", no_real_llm)
        monkeypatch.setattr(ArxivResumePost, "_client", lambda _self: self.web.client())
        monkeypatch.setattr(LinkResumePost, "_client", lambda _self: self.web.client())
        real, clock = scheduler_module.SchedulerPost, self.clock

        class ClockedScheduler(real):  # type: ignore[valid-type, misc]
            def __init__(self, mg: Any, **kw: Any) -> None:
                super().__init__(mg, now=clock.now, **kw)

        monkeypatch.setattr(scheduler_module, "SchedulerPost", ClockedScheduler)

    made_with: Any = None  # a test may wrap the client the CLI builds (see ``_without``)

    def _make_mg(self, settings: Settings) -> StubMG:
        self.made += 1
        self.mg.settings = settings
        return self.mg if self.made_with is None else self.made_with(self.mg)

    def configure(self, **options: Any) -> Path:
        """(Re)write the configuration file; see :func:`write_config`."""
        self.config = write_config(self.root, **options)
        return self.config

    def store(self) -> ScheduledStore:
        """The store the scheduler saves into (``<data_dir>/scheduled``)."""
        return ScheduledStore(self.root / "data")

    def saved(self) -> list[SavedPost]:
        """The saved posts still waiting, in time order."""
        return self.store().pending()

    @property
    def blacklist_path(self) -> Path:  # noqa: D102
        return self.root / "data" / "arxiv_blacklist.json"

    def blacklisted(self) -> list[str]:
        """Ids in the blacklist file ([] when there is no file)."""
        if not self.blacklist_path.exists():
            return []
        return [e["id"] for e in json.loads(self.blacklist_path.read_text(encoding="utf-8"))["articles"]]  # noqa: E501

    def blacklist(self, *ids: str) -> None:
        """Pre-populate the blacklist file."""
        self.blacklist_path.parent.mkdir(parents=True, exist_ok=True)
        self.blacklist_path.write_text(
            json.dumps({"articles": [{"id": i, "link": PDF_LINK.format(i), "title": "old"} for i in ids]}),  # noqa: E501
            encoding="utf-8",
        )

    def invoke(self, argv: list[str], text: str | None = None) -> Result:
        """Run the CLI; an unhandled exception is raised here (exit code 1 must mean "something failed")."""  # noqa: E501
        return runner.invoke(cli.app, argv, input=text, catch_exceptions=False)

    def chat(self, *lines: str, yes: bool = False) -> Result:
        """``mediaguru chat`` fed with ``lines`` and then ``/quit``."""
        return self.invoke(["chat", *(["-y"] if yes else [])], "\n".join([*lines, "/quit"]) + "\n")

    def tool(self, *args: str, text: str | None = None) -> Result:
        """``mediaguru scheduler ...``."""
        return self.invoke(["scheduler", *args], text)


@pytest.fixture(autouse=True)
def _restore_log_level() -> Iterator[None]:
    """The CLI's root callback sets the ``mediaguru`` log level (even for ``--help``): put it back afterwards."""
    logger = logging.getLogger("mediaguru")
    level = logger.level
    yield
    logger.setLevel(level)


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return Bench(tmp_path, monkeypatch)


# ========================================================================================== helpers


def squash(res: Result) -> str:
    """The whole output with every run of whitespace collapsed (panels wrap and pad)."""
    return " ".join(res.output.split())


def _without(client: StubMG, **fields: Any) -> StubMG:
    """``client`` as if the chat had started with these settings fields changed."""
    client.settings = replace(client.settings, **fields)
    return client


def ok(res: Result) -> Result:
    """Assert a clean exit and return the result."""
    assert res.exit_code == 0, res.output
    return res


def link_block(text: str, link: str, tags: str = TAGS) -> bool:
    """True when ``text`` ends with ``link`` on its own paragraph followed by the hashtags."""
    return text.endswith(f"\n\n{link}\n\n{tags}") and text.count(link) == 1


def errs(res: Result) -> str:
    """What went to stderr (the red lines), whitespace collapsed."""
    return " ".join(res.stderr.split())


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A moment of December 2026."""
    return datetime(2026, 12, day, hour, minute)


def threads(bench: Bench) -> list[Call]:
    """The real thread sends."""
    return [c for c in bench.mg.sent if c.kind == "thread"]


def assert_all_end_with_link(bench: Bench, link: str, count: int = 4) -> None:
    """Every real single post is ``... <link> <hashtags>`` with the link once, on its own paragraph."""
    texts = bench.mg.texts()
    assert len(texts) == count, texts
    assert all(link_block(t, link) for t in texts), texts


# ===================================================================================== a normal turn and /post


def test_a_turn_is_drafted_with_the_real_session_and_shown(bench: Bench) -> None:  # noqa: D103
    res = ok(bench.chat("/write market risk"))
    assert bench.llm.instructions == ["market risk"]
    for needle in ("LINKEDIN", "pt-BR", "en-US", "Post 2 (x pt-BR) about market risk", "/3000", "/4000"):  # noqa: E501
        assert needle in res.output
    assert bench.mg.calls == []  # nothing is sent without /post


def test_post_publishes_each_draft_once_with_no_preflight(bench: Bench) -> None:  # noqa: D103
    ok(bench.chat("/write market risk", "/post", "y"))
    assert [(c.platform, c.dry_run) for c in bench.mg.calls] == [
        ("linkedin", False),
        ("x", False),
        ("linkedin", False),
        ("x", False),
    ]
    assert [c.text.split(" about")[0] for c in bench.mg.sent] == [
        "Post 1 (linkedin pt-BR)",
        "Post 2 (x pt-BR)",
        "Post 3 (linkedin en-US)",  # noqa: D103
        "Post 4 (x en-US)",
    ]


def test_post_asks_first_and_a_no_sends_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/write market risk", "/post", "n"))
    assert "Publish 4 posts (2 LinkedIn, 2 X)?" in res.output
    assert bench.mg.calls == []
    assert bench.llm.instructions == ["market risk"]  # the "n" was the answer, not a new instruction


def _next_time(post: SavedPost, hour: int, minute: int, before: datetime, after: datetime) -> bool:
    """``post.when`` is the next HH:MM after the moment the command ran (today, or tomorrow when already past)."""
    return (post.when.hour, post.when.minute) == (hour, minute) and before < post.when <= after + timedelta(days=1)


def test_schedule_command_saves_and_sends_nothing(bench: Bench) -> None:
    before = datetime.now()  # noqa: DTZ005
    res = ok(bench.chat("/write market risk", "/schedule 14:30"))
    after = datetime.now()  # noqa: DTZ005
    assert bench.mg.calls == []  # no apost / post / thread, no dry-run either
    [post] = bench.saved()
    assert post.subject == "market risk"
    assert _next_time(post, 14, 30, before, after)
    assert [(d.platform, d.language) for d in post.drafts] == [
        ("linkedin", "pt-BR"),
        ("x", "pt-BR"),
        ("linkedin", "en-US"),
        ("x", "en-US"),
    ]
    assert post.drafts[1].text.startswith("Post 2 (x pt-BR) about market risk")
    assert f"saved for {post.when:%Y-%m-%d %H:%M}: market risk" in res.output
    assert "waiting" not in res.output
    assert bench.llm.instructions == ["market risk"]


def test_schedule_with_filter_saves_only_the_selection(bench: Bench) -> None:
    ok(bench.chat("/write market risk", "/schedule x en-US 14:30"))
    assert bench.mg.calls == []
    [post] = bench.saved()
    assert [(d.platform, d.language) for d in post.drafts] == [("x", "en-US")]


def test_schedule_keeps_the_thread_parts(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/write market risk", "/schedule x pt-BR 07:05"))
    [post] = bench.saved()
    [draft] = post.drafts
    assert draft.thread
    assert len(draft.parts) == 3
    assert bench.mg.calls == []


def test_publish_prompt_hhmm_answer_saves(bench: Bench) -> None:
    before = datetime.now()  # noqa: DTZ005
    res = ok(bench.chat("/write market risk", "/post", "n", "09:00"))
    after = datetime.now()  # noqa: DTZ005
    assert "Schedule 4 posts (2 LinkedIn, 2 X)? [HH:MM]" in res.output
    assert bench.mg.calls == []
    [post] = bench.saved()
    assert _next_time(post, 9, 0, before, after)
    assert post.subject == "market risk"
    assert len(post.drafts) == 4
    assert bench.llm.instructions == ["market risk"]  # "n" and "09:00" were answers


def test_publish_prompt_non_time_answer_saves_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/write market risk", "/post", "n", "after lunch"))
    assert bench.mg.calls == []
    assert bench.saved() == []
    assert "saved for" not in res.output


def test_arxiv_hhmm_answer_saves_the_paper_and_blacklists_it(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv", "n", "19:00", "/arxiv dry"))
    assert bench.mg.sent == []
    [post] = bench.saved()
    assert post.subject.startswith(f"Paper {FIRST} on factor momentum")
    assert (post.when.hour, post.when.minute) == (19, 0)
    assert bench.blacklisted() == [FIRST]  # saved = taken: the next /arxiv offers the other papers
    assert bench.llm.menus[1] == [SECOND, THIRD]
    assert f"{FIRST} added to the blacklist" in squash(res)


def test_arxiv_hhmm_answer_does_not_say_nothing_sent(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv", "n", "19:00"))
    assert len(bench.saved()) == 1
    assert "saved for" in res.output
    assert "nothing sent" not in res.output


def test_arxiv_saved_but_blacklist_unwritable_is_a_warning(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_self: Blacklist, _article: object) -> None:
        raise ConfigError("cannot write the arXiv blacklist: disk full")

    monkeypatch.setattr(Blacklist, "add", refuse)
    res = ok(bench.chat("/arxiv", "n", "19:00"))
    assert len(bench.saved()) == 1  # the post is saved either way
    assert "warning: saved, but cannot write the arXiv blacklist: disk full" in errs(res)
    assert "added to the blacklist" not in res.output


def test_publish_prompt_end_of_input_at_the_time_question_saves_nothing(bench: Bench) -> None:
    res = bench.invoke(["chat"], "/write market risk\n/post\nn\n")
    assert res.exit_code == 0, res.output
    assert bench.mg.calls == []
    assert bench.saved() == []


def test_dry_validates_everything_and_sends_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/write market risk", "/dry"))
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4
    assert bench.mg.sent == []
    assert "Publish 4 posts" not in res.output
    assert res.output.count("dry-run") == 4


def test_post_filters_by_platform_and_language(bench: Bench) -> None:
    ok(bench.chat("/write market risk", "/post x en-US", "/post LinkedIn", yes=True))
    assert [(c.platform, c.text.split(" about")[0]) for c in bench.mg.sent] == [
        ("x", "Post 4 (x en-US)"),
        ("linkedin", "Post 1 (linkedin pt-BR)"),
        ("linkedin", "Post 3 (linkedin en-US)"),
    ]


def test_without_languages_there_is_one_post_per_platform(bench: Bench) -> None:
    bench.configure(languages=None)
    res = ok(bench.chat("/write market risk", "/post", "y"))
    assert [c.platform for c in bench.mg.sent] == ["linkedin", "x"]
    assert "pt-BR" not in res.output
    assert "Publish 2 posts (1 LinkedIn, 1 X)?" in res.output
    assert "===LINKEDIN===" in bench.llm.chats[0].system
    assert "===X===" in bench.llm.chats[0].system


def test_platforms_setting_limits_the_drafts(bench: Bench) -> None:
    bench.configure(languages=None, platforms=("x",))
    ok(bench.chat("/write market risk", "/post", "y"))
    assert [c.platform for c in bench.mg.sent] == ["x"]


def test_thread_mode_drafts_and_posts_a_reply_chain(bench: Bench) -> None:  # noqa: D103
    res = ok(bench.chat("/thread on", "/write market risk", "/post", "y"))
    chains = threads(bench)
    assert [len(c.parts) for c in chains] == [3, 3]
    assert chains[0].parts[0].startswith("1/ Post 2 (x pt-BR)")
    assert [c.kind for c in bench.mg.sent] == ["post", "thread", "post", "thread"]
    assert "X THREAD" in res.output
    assert "is a THREAD" in bench.llm.chats[0].prompts[0]


def test_thread_off_returns_to_single_posts(bench: Bench) -> None:
    res = ok(bench.chat("/thread on", "/thread off", "/write market risk", "/post", "y"))
    assert threads(bench) == []
    assert "a single post" in res.output
    assert "Every X block is a single post" in bench.llm.chats[0].prompts[0]


def fit_prompts(bench: Bench) -> int:
    """How many requests the shared fit step sent to the fake model (every one answered "too long")."""
    return sum(len(c.prompts) for c in bench.llm.of("fit"))


def test_drafts_over_the_limit_are_flagged_and_refused(bench: Bench) -> None:
    bench.configure(tier="free")
    bench.llm.pad = 400
    res = ok(bench.chat("/write market risk", "/post"))
    assert bench.mg.calls == []
    assert bench.llm.instructions == ["market risk"]  # no confirmation was asked, so nothing was swallowed
    assert "nothing sent: ask the LLM to shorten those posts first" in errs(res)
    assert [kind for kind, _ in bench.llm.log].count("author") == 2  # the draft and one "shorten" request
    assert fit_prompts(bench) == 6  # two X posts, three attempts each, none fits


def test_drafts_over_the_limit_are_shortened_once_and_then_sent(bench: Bench) -> None:
    bench.configure(tier="free")
    bench.llm.pad = 400
    bench.llm.pad_stays = False
    ok(bench.chat("/write market risk", "/post", "y"))
    assert len(bench.mg.sent) == 4
    assert all("padding" not in t for t in bench.mg.texts())


def test_a_failed_platform_makes_the_chat_exit_1(bench: Bench) -> None:
    bench.mg.fail = {"x"}
    res = bench.chat("/write market risk", "/post", "y")
    assert res.exit_code == 1
    assert res.output.count("FAILED") == 2
    assert res.output.count("OK") == 2


def test_an_unusable_model_turn_is_one_red_line_and_the_chat_goes_on(bench: Bench) -> None:
    bench.llm.errors["author"] = ConfigError("no provider is usable")
    res = bench.chat("/write market risk", "/help")
    assert res.exit_code == 0
    assert "no provider is usable" in errs(res)
    assert res.output.count("/scheduler [dry] DAYS") == 2  # the banner and /help


def test_proofreader_off_creates_no_reviewer(bench: Bench) -> None:
    ok(bench.chat("/write market risk"))
    assert bench.llm.of("reviewer") == []
    assert len(bench.llm.of("author")) == 1


def test_proofreader_with_no_issues_keeps_the_first_drafts(bench: Bench) -> None:
    bench.configure(proofreader=True)
    ok(bench.chat("/write market risk", "/post", "y"))
    assert len(bench.llm.of("reviewer")) == 2  # one review per platform, not per draft
    assert len(bench.llm.chats[0].prompts) == 1
    assert not any(t.startswith("Revised") for t in bench.mg.texts())
    assert "Post 1 (linkedin pt-BR)" in bench.llm.reviewed[0] or "Post 1 (linkedin pt-BR)" in bench.llm.reviewed[1]


def test_proofreader_findings_make_the_author_revise(bench: Bench) -> None:
    bench.configure(proofreader=True)
    bench.llm.findings = "1. The claim in the first line has no evidence."
    ok(bench.chat("/write market risk", "/post", "y"))
    assert len(bench.llm.of("reviewer")) == 2
    assert len(bench.llm.chats[0].prompts) == 2
    assert bench.llm.chats[0].prompts[1].startswith("An adversarial reviewer")
    assert all(t.startswith("Revised Post") for t in bench.mg.texts())


# ====================================================================================================== /common_topic


def test_common_topic_dry_validates_without_asking_or_sending(bench: Bench) -> None:
    res = ok(bench.chat("/common_topic dry"))
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4
    assert bench.mg.sent == []
    assert "Publish 4 posts" not in res.output
    assert "common topic" in res.output
    assert "market risk" in res.output
    assert res.output.count("dry-run") == 4


def test_common_topic_trend_searches_the_web_then_writes_about_the_finding(bench: Bench) -> None:
    res = ok(bench.chat("/common_topic dry trend"))
    [research] = bench.llm.of("research")
    assert research.web_search is True  # type: ignore[attr-defined]
    assert "market risk" in research.prompts[0]
    assert "trending" in res.output
    assert "Rates repricing" in res.output
    [author] = bench.llm.of("author")
    assert "Rates repricing" in author.prompts[0]  # the post is about the finding, not the bare topic
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4
    assert bench.mg.sent == []


def test_common_topic_trend_publishes_after_confirmation(bench: Bench) -> None:
    ok(bench.chat("/common_topic trend", yes=True))
    assert len(bench.mg.sent) == 4


def test_common_topic_trend_search_failure_is_a_red_line_and_the_chat_goes_on(bench: Bench) -> None:
    bench.llm.errors["research"] = ConfigError("web search unavailable")
    res = ok(bench.chat("/common_topic trend", "/help"))
    assert "web search unavailable" in errs(res)
    assert bench.mg.calls == []
    assert res.output.count("/common_topic [dry]") == 2


def test_topics_added_to_the_config_while_the_chat_runs_are_found(bench: Bench) -> None:
    """The chat started when ``config.toml`` had no topics; they were added since (the reported "no topics" error)."""
    bench.made_with = lambda client: _without(client, common_topics=())
    res = ok(bench.chat("/common_topic dry trend"))
    assert "no topics" not in errs(res)
    assert "market risk" in res.output
    assert bench.llm.of("research")


def test_a_config_that_still_has_no_topics_keeps_the_red_line_after_the_refresh(bench: Bench) -> None:
    bench.configure(topics=None)
    res = ok(bench.chat("/common_topic trend", "/github trend", "/help"))
    assert errs(res).count("no topics to post about") == 1
    assert "no subject" in errs(res)
    assert bench.llm.chats == []


def test_a_broken_config_edit_does_not_stop_the_chat(bench: Bench) -> None:
    def break_config_after_start(client: StubMG) -> StubMG:
        _without(client, common_topics=())
        bench.config.write_text("[llm\n", encoding="utf-8")
        return client

    bench.made_with = break_config_after_start
    res = ok(bench.chat("/common_topic", "/help"))
    assert "no topics to post about" in errs(res)
    assert res.output.count("/common_topic [dry]") == 2


def test_common_topic_with_yes_publishes_after_a_dry_preflight(bench: Bench) -> None:
    res = ok(bench.chat("/common_topic", yes=True))
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4 + [False] * 4
    assert [c.platform for c in bench.mg.sent] == ["linkedin", "x", "linkedin", "x"]
    assert all("about market risk" in t for t in bench.mg.texts())
    assert res.output.count("OK") == 4
    assert "https://x.test/" in res.output


def test_common_topic_confirmation_yes_publishes(bench: Bench) -> None:
    res = ok(bench.chat("/common_topic", "y"))
    assert "Publish 4 posts (2 LinkedIn, 2 X)?" in res.output
    assert len(bench.mg.sent) == 4
    assert len(bench.llm.instructions) == 1  # only the pipeline's own instruction, the "y" was the answer


def test_common_topic_confirmation_no_publishes_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/common_topic", "n"))
    assert bench.mg.calls == []
    assert "nothing sent" in res.output
    assert "OK" not in res.output


def test_common_topic_asks_the_model_about_the_topic(bench: Bench) -> None:
    ok(bench.chat("/common_topic", yes=True))
    assert bench.llm.instructions[0].startswith("Write a post about this topic: market risk.")


def test_common_topic_picks_one_of_the_configured_topics(bench: Bench) -> None:
    topics = ["volatility targeting", "tail hedging", "carry trades"]
    bench.configure(topics=";".join(topics))
    ok(bench.chat("/common_topic", yes=True))
    chosen = [t for t in topics if t in bench.llm.instructions[0]]
    assert len(chosen) == 1
    assert all(chosen[0] in text for text in bench.mg.texts())


def test_common_topic_never_picks_an_empty_topic(bench: Bench) -> None:
    bench.configure(topics=" ; ;gamma scalping; ")
    ok(bench.chat("/common_topic dry"))
    assert "this topic: gamma scalping." in bench.llm.instructions[0]


def test_common_topic_follows_the_thread_toggle(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/common_topic", yes=True))
    assert [len(c.parts) for c in threads(bench)] == [3, 3]
    assert [c.kind for c in bench.mg.sent] == ["post", "thread", "post", "thread"]
    assert "is a THREAD" in bench.llm.chats[0].prompts[0]


def test_common_topic_is_a_single_post_when_the_toggle_is_off(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/thread off", "/common_topic", yes=True))
    assert threads(bench) == []


def test_common_topic_without_topics_is_a_red_line_and_calls_no_model(bench: Bench) -> None:
    bench.configure(topics=None)
    res = ok(bench.chat("/common_topic", "/help"))
    assert "no topics to post about" in errs(res)
    assert bench.llm.chats == []
    assert bench.mg.calls == []
    assert res.output.count("/common_topic [dry]") == 2  # still alive: /help printed the table again


def test_common_topic_without_languages(bench: Bench) -> None:
    bench.configure(languages=None)
    res = ok(bench.chat("/common_topic", yes=True))
    assert [c.platform for c in bench.mg.sent] == ["linkedin", "x"]
    assert res.output.count("OK") == 2


def test_common_topic_proofreader_off_has_no_review(bench: Bench) -> None:
    ok(bench.chat("/common_topic", yes=True))
    assert bench.llm.of("reviewer") == []
    assert len(bench.llm.of("author")) == 1


def test_common_topic_proofreader_with_no_issues_publishes_the_first_drafts(bench: Bench) -> None:
    bench.configure(proofreader=True)
    ok(bench.chat("/common_topic", yes=True))
    assert len(bench.llm.of("reviewer")) == 2
    assert len(bench.llm.of("author")[0].prompts) == 1
    assert not any("Revised" in t for t in bench.mg.texts())


def test_common_topic_proofreader_findings_are_revised_before_publishing(bench: Bench) -> None:
    bench.configure(proofreader=True)
    bench.llm.findings = "1. Overclaims causality."
    ok(bench.chat("/common_topic", yes=True))
    assert len(bench.llm.of("reviewer")) == 2
    assert len(bench.llm.of("author")[0].prompts) == 2
    assert len(bench.mg.sent) == 4
    assert all(t.startswith("Revised Post") and "about market risk" in t for t in bench.mg.texts())


def test_common_topic_reviewer_sees_the_drafts_of_its_platform_only(bench: Bench) -> None:
    bench.configure(proofreader=True)
    ok(bench.chat("/common_topic dry"))
    by_platform = {
        ("LinkedIn" if "LinkedIn" in c.system.split("written for")[1][:12] else "X"): c
        for c in bench.llm.of("reviewer")
    }
    assert "(linkedin pt-BR)" in by_platform["LinkedIn"].prompts[0]
    assert "(x pt-BR)" not in by_platform["LinkedIn"].prompts[0]
    assert "(x en-US)" in by_platform["X"].prompts[0]


def test_common_topic_one_platform_failing_exits_1_but_publishes_the_rest(bench: Bench) -> None:
    bench.mg.fail = {"x"}
    res = bench.chat("/common_topic", yes=True)
    assert res.exit_code == 1
    assert res.output.count("OK") == 2
    assert res.output.count("FAILED") == 2
    assert "platform said no" in res.output


def test_common_topic_all_platforms_failing_exits_1(bench: Bench) -> None:
    bench.mg.fail = {"x", "linkedin"}
    res = bench.chat("/common_topic", yes=True)
    assert res.exit_code == 1
    assert res.output.count("FAILED") == 4


def test_common_topic_unavailable_model_is_a_red_line(bench: Bench) -> None:
    bench.llm.errors["author"] = ConfigError("LLM provider unavailable")
    res = ok(bench.chat("/common_topic", "/help"))
    assert "LLM provider unavailable" in errs(res)
    assert bench.mg.calls == []


def test_common_topic_drafts_that_do_not_fit_are_never_sent(bench: Bench) -> None:
    bench.configure(tier="free")
    bench.llm.pad = 400
    res = ok(bench.chat("/common_topic", yes=True))
    assert bench.mg.calls == []
    assert "x/pt-BR" in errs(res)
    assert "x/en-US" in errs(res)
    assert fit_prompts(bench) == 6


def test_common_topic_shortens_an_over_long_draft_then_publishes(bench: Bench) -> None:
    bench.configure(tier="free")
    bench.llm.pad = 400
    bench.llm.pad_stays = False
    ok(bench.chat("/common_topic", yes=True))
    assert len(bench.mg.sent) == 4


# ========================================================================================================== /arxiv


def test_arxiv_searches_selects_downloads_summarizes_drafts_and_publishes(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv", yes=True))
    urls = bench.web.urls()
    assert "search_query=cat%3Aq-fin" in urls[0] or "search_query=cat:q-fin" in urls[0]
    assert urls[-1] == PDF_LINK.format(FIRST)  # the paper the selector chose (the first of the menu)
    assert bench.llm.menus == [list(ARXIV_IDS)]
    assert [k for k, _ in bench.llm.log][:2] == ["select", "arxiv_summary"]
    assert "in about 500 characters" in bench.llm.summaries[0]
    assert f"arXiv {FIRST}" in res.output
    assert "Paper 2612.00003 on factor momentum" in squash(res)
    assert "summary (500 characters)" in res.output
    assert "Directly usable on a trading desk." in res.output
    assert_all_end_with_link(bench, PDF_LINK.format(FIRST))
    assert bench.blacklisted() == [FIRST]
    assert f"{FIRST} added to the blacklist" in res.output


def test_arxiv_saves_the_pdf_and_the_summary(bench: Bench) -> None:
    ok(bench.chat("/arxiv", yes=True))
    folder = bench.root / "data" / "arxiv"
    assert (folder / f"{FIRST}.pdf").read_bytes().startswith(b"%PDF")
    assert len((folder / f"{FIRST}.summary.txt").read_text(encoding="utf-8")) == 500


def test_arxiv_asks_the_model_for_the_link_of_the_paper_only(bench: Bench) -> None:
    ok(bench.chat("/arxiv", yes=True))
    assert f"MUST include this link: {PDF_LINK.format(FIRST)} and no other link" in bench.llm.instructions[0]


def test_arxiv_drafts_one_post_per_platform_and_language(bench: Bench) -> None:
    ok(bench.chat("/arxiv dry"))
    assert [(c.platform, c.dry_run) for c in bench.mg.calls] == [
        ("linkedin", True),
        ("x", True),
        ("linkedin", True),
        ("x", True),
    ]


@pytest.mark.parametrize("style", ["middle", "after_tags", "twice", "markdown", "start", "omitted", "parens"])
def test_arxiv_puts_the_link_after_the_text_and_before_the_hashtags(bench: Bench, style: str) -> None:
    bench.llm.link_style = style
    ok(bench.chat("/arxiv", yes=True))
    assert_all_end_with_link(bench, PDF_LINK.format(FIRST))
    assert all(t.startswith("Post ") for t in bench.mg.texts())


def test_arxiv_second_run_skips_the_paper_it_posted(bench: Bench) -> None:
    ok(bench.chat("/arxiv", "/arxiv", yes=True))
    assert bench.llm.menus == [[FIRST, SECOND, THIRD], [SECOND, THIRD]]
    assert bench.blacklisted() == [FIRST, SECOND]
    texts = bench.mg.texts()
    assert all(link_block(t, PDF_LINK.format(FIRST)) for t in texts[:4])
    assert all(link_block(t, PDF_LINK.format(SECOND)) for t in texts[4:])


def test_arxiv_a_new_chat_session_still_knows_the_blacklist(bench: Bench) -> None:
    ok(bench.chat("/arxiv", yes=True))
    ok(bench.chat("/arxiv", yes=True))
    assert bench.llm.menus[1] == [SECOND, THIRD]


def test_arxiv_blacklist_records_the_posted_link_and_title(bench: Bench) -> None:
    ok(bench.chat("/arxiv", yes=True))
    [item] = json.loads(bench.blacklist_path.read_text(encoding="utf-8"))["articles"]
    assert item["id"] == FIRST
    assert item["link"] == PDF_LINK.format(FIRST)
    assert item["title"] == "Paper 2612.00003 on factor momentum wrapped"
    assert item["posted_at"]


def test_arxiv_dry_never_asks_never_sends_never_blacklists(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv dry"))
    assert bench.mg.sent == []
    assert len(bench.mg.dry) == 4
    assert not bench.blacklist_path.exists()
    assert "Publish 4 posts" not in res.output
    assert "added to the blacklist" not in res.output
    assert res.output.count("dry-run") == 4


def test_arxiv_dry_twice_offers_the_same_paper_again(bench: Bench) -> None:
    ok(bench.chat("/arxiv dry", "/arxiv dry"))
    assert bench.llm.menus == [list(ARXIV_IDS), list(ARXIV_IDS)]


def test_arxiv_declined_confirmation_sends_and_blacklists_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv", "n"))
    assert "Publish 4 posts (2 LinkedIn, 2 X)?" in res.output
    assert bench.mg.calls == []
    assert not bench.blacklist_path.exists()
    assert "nothing sent" in res.output
    assert "added to the blacklist" not in res.output


def test_arxiv_declined_paper_is_offered_again(bench: Bench) -> None:
    ok(bench.chat("/arxiv", "n", "", "/arxiv", "y"))  # "" = no time to schedule
    assert bench.llm.menus == [list(ARXIV_IDS), list(ARXIV_IDS)]
    assert bench.blacklisted() == [FIRST]


def test_arxiv_confirmed_publishes_and_blacklists(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv", "y"))
    assert len(bench.mg.sent) == 4
    assert bench.blacklisted() == [FIRST]
    assert "added to the blacklist" in res.output
    assert len(bench.llm.instructions) == 1


def test_arxiv_every_platform_failing_exits_1_and_does_not_blacklist(bench: Bench) -> None:
    bench.mg.fail = {"x", "linkedin"}
    res = bench.chat("/arxiv", yes=True)
    assert res.exit_code == 1
    assert res.output.count("FAILED") == 4
    assert not bench.blacklist_path.exists()
    assert "added to the blacklist" not in res.output


def test_arxiv_one_platform_accepting_is_enough_to_blacklist(bench: Bench) -> None:
    bench.mg.fail = {"x"}
    res = bench.chat("/arxiv", yes=True)
    assert res.exit_code == 1
    assert bench.blacklisted() == [FIRST]


def test_arxiv_failed_paper_is_offered_again(bench: Bench) -> None:
    bench.mg.fail = {"x", "linkedin"}
    bench.chat("/arxiv", "/arxiv", yes=True)
    assert bench.llm.menus == [list(ARXIV_IDS), list(ARXIV_IDS)]


def test_arxiv_every_recent_paper_blacklisted_is_a_red_line(bench: Bench) -> None:
    bench.blacklist(*ARXIV_IDS)
    res = ok(bench.chat("/arxiv", "/help"))
    assert "no new arXiv q-fin paper to post" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []
    assert not any("/pdf/" in u for u in bench.web.urls())
    assert res.output.count("/arxiv [dry] [LINK]") == 2


def test_arxiv_blacklisted_papers_are_not_offered_to_the_model(bench: Bench) -> None:
    bench.blacklist(FIRST)
    ok(bench.chat("/arxiv dry"))
    assert bench.llm.menus == [[SECOND, THIRD]]
    assert any(u == PDF_LINK.format(SECOND) for u in bench.web.urls())


def test_arxiv_the_model_can_choose_another_paper(bench: Bench) -> None:
    bench.llm.pick = 1
    res = ok(bench.chat("/arxiv", yes=True))
    assert bench.blacklisted() == [SECOND]
    assert_all_end_with_link(bench, PDF_LINK.format(SECOND))
    assert f"arXiv {SECOND}" in res.output


def test_arxiv_an_unusable_choice_is_asked_again_then_falls_back_to_topic_matching(bench: Bench) -> None:
    bench.llm.select_text = "ID: 9999.99999\nREASON: trust me"
    res = ok(bench.chat("/arxiv", yes=True))
    assert bench.llm.selections == 2
    assert bench.blacklisted() == [FIRST]  # no paper matches a topic better: the newest one
    assert "trust me" not in res.output


def test_arxiv_a_summary_far_from_the_target_gets_one_rewrite_request(bench: Bench) -> None:
    bench.llm.bad_first_summary = True
    res = ok(bench.chat("/arxiv", yes=True))
    [chat] = bench.llm.of("arxiv_summary")
    assert len(chat.prompts) == 2
    assert chat.prompts[1].startswith("This is 60 characters.")
    assert "summary (500 characters)" in res.output


def test_arxiv_dry_keyword_in_any_case_and_position(bench: Bench) -> None:
    ok(bench.chat("/arxiv DRY", f"/arxiv {ABS_LINK.format(SECOND)} Dry"))
    assert bench.mg.sent == []
    assert not bench.blacklist_path.exists()
    assert len(bench.mg.dry) == 8


def test_arxiv_needs_at_most_one_link_and_one_dry(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv dry dry", "/arxiv one two", "/arxiv a b dry"))
    assert errs(res).count("usage: /arxiv [dry] [LINK]") == 3
    assert bench.web.requests == []
    assert bench.llm.chats == []


# -- /arxiv LINK -------------------------------------------------------------------------------------------------


def test_arxiv_with_an_abs_link_processes_that_paper_without_searching(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {ABS_LINK.format(SECOND)}", yes=True))
    assert not any("search_query" in u for u in bench.web.urls())
    assert any("id_list=2612.00002" in u for u in bench.web.urls())
    assert bench.llm.menus == []
    assert "chosen by you" in res.output
    assert_all_end_with_link(bench, PDF_LINK.format(SECOND))
    assert bench.blacklisted() == [SECOND]


@pytest.mark.parametrize(
    "link",
    [
        "https://arxiv.org/pdf/2612.00001",
        "https://arxiv.org/pdf/2612.00001v3",
        "https://arxiv.org/pdf/2612.00001.pdf",
        "http://arxiv.org/abs/2612.00001v2",
        "https://www.arxiv.org/abs/2612.00001",
    ],
)
def test_arxiv_accepts_every_form_of_arxiv_link(bench: Bench, link: str) -> None:
    ok(bench.chat(f"/arxiv {link}", yes=True))
    assert_all_end_with_link(bench, PDF_LINK.format(THIRD))


def test_arxiv_link_of_an_unknown_paper_is_a_red_line(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {ABS_LINK.format('2699.99999')}", "/help"))
    assert "arXiv has no paper 2699.99999" in errs(res)
    assert bench.mg.calls == []


def test_arxiv_link_of_a_blacklisted_paper_warns_and_still_posts(bench: Bench) -> None:
    bench.blacklist(SECOND)
    res = ok(bench.chat(f"/arxiv {ABS_LINK.format(SECOND)}", yes=True))
    assert "already in the blacklist (posted before)" in errs(res)
    assert len(bench.mg.sent) == 4
    assert bench.blacklisted() == [SECOND]  # not added twice


def test_arxiv_link_of_a_blacklisted_paper_can_be_declined(bench: Bench) -> None:
    bench.blacklist(SECOND)
    res = ok(bench.chat(f"/arxiv {ABS_LINK.format(SECOND)}", "n"))
    assert "already in the blacklist" in errs(res)
    assert bench.mg.calls == []


def test_arxiv_with_a_drive_link_downloads_the_shared_pdf(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {DRIVE_VIEW}", yes=True))
    assert bench.web.urls()[-1] == f"https://drive.google.com/uc?export=download&id={DRIVE_ID}"
    assert bench.llm.menus == []
    assert_all_end_with_link(bench, DRIVE_VIEW)
    assert bench.blacklisted() == [f"drive-{DRIVE_ID}"]
    assert "Drive risk report" in squash(res)  # the title is read from the PDF


def test_arxiv_drive_link_posted_twice_is_flagged_the_second_time(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {DRIVE_VIEW}", f"/arxiv {DRIVE_VIEW}", yes=True))
    assert errs(res).count("already in the blacklist") == 1
    assert bench.blacklisted() == [f"drive-{DRIVE_ID}"]


def test_arxiv_with_a_pdf_link_outside_arxiv(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {PDF_URL}", yes=True))
    assert_all_end_with_link(bench, PDF_URL)
    assert "Quarterly risk report" in squash(res)
    [ident] = bench.blacklisted()
    assert ident.startswith("url-")


def test_arxiv_link_that_is_not_a_pdf_is_a_red_line(bench: Bench) -> None:
    res = ok(bench.chat(f"/arxiv {HTML_URL}", "/help"))
    assert "did not return a PDF" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []
    assert not bench.blacklist_path.exists()
    assert res.output.count("/arxiv [dry] [LINK]") == 2


@pytest.mark.parametrize("link", ["ftp://example.com/a.pdf", "notalink", "www.example.com/a.pdf", "mailto:a@b.co"])
def test_arxiv_link_that_is_not_http_is_a_red_line(bench: Bench, link: str) -> None:
    res = ok(bench.chat(f"/arxiv {link}", "/help"))
    assert "not a link to a PDF" in errs(res)
    assert bench.web.requests == []


def test_arxiv_link_to_an_arxiv_page_that_is_not_a_paper(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv https://arxiv.org/list/q-fin/recent"))
    assert "not an arXiv paper link" in errs(res)
    assert bench.web.requests == []


def test_arxiv_malformed_link_is_a_red_line_not_a_crash(bench: Bench) -> None:
    res = ok(bench.chat("/arxiv http://[abc", "/help"))
    assert "not a" in errs(res)
    assert res.output.count("/arxiv [dry] [LINK]") == 2


# -- /arxiv failing before anything is sent ----------------------------------------------------------------------


def test_arxiv_api_down_is_a_red_line_and_the_chat_goes_on(bench: Bench) -> None:
    bench.web.api_status = 500
    res = ok(bench.chat("/arxiv", "/common_topic", yes=True))
    assert "export.arxiv.org failed" in errs(res)
    assert len(bench.mg.sent) == 4  # the later /common_topic still works
    assert bench.llm.menus == []


def test_arxiv_unusable_model_is_a_red_line(bench: Bench) -> None:
    bench.llm.errors["select"] = ConfigError("LLM request failed: timeout")
    res = ok(bench.chat("/arxiv", yes=True))
    assert "LLM request failed: timeout" in errs(res)
    assert bench.mg.calls == []
    assert not bench.blacklist_path.exists()


def test_arxiv_corrupt_blacklist_stops_before_sending(bench: Bench) -> None:
    bench.blacklist_path.parent.mkdir(parents=True)
    bench.blacklist_path.write_text("not json", encoding="utf-8")
    res = ok(bench.chat("/arxiv", yes=True))
    assert "unreadable" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []


def test_arxiv_blacklist_that_cannot_be_updated_is_a_warning_after_the_posts_went_out(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_self: Blacklist, _article: object) -> None:
        raise ConfigError("cannot write the arXiv blacklist: disk full")

    monkeypatch.setattr(Blacklist, "add", refuse)
    res = bench.chat("/arxiv", yes=True)
    assert res.exit_code == 0
    assert len(bench.mg.sent) == 4
    assert "warning: cannot write the arXiv blacklist: disk full" in errs(res)
    assert "added to the blacklist" not in res.output


def test_arxiv_posts_with_a_foreign_link_are_never_sent(bench: Bench) -> None:
    bench.llm.extra_link = "https://evil.example/x"
    res = ok(bench.chat("/arxiv", yes=True))
    assert "links that are not the paper's: https://evil.example/x" in errs(res)
    assert bench.mg.calls == []
    assert not bench.blacklist_path.exists()


def test_arxiv_a_summary_the_model_leaves_empty_is_a_red_line(bench: Bench) -> None:
    bench.llm.errors["arxiv_summary"] = ValidationError("the model returned an empty summary")
    res = ok(bench.chat("/arxiv", yes=True))
    assert "empty summary" in errs(res)
    assert bench.mg.calls == []


def test_arxiv_posts_that_do_not_fit_the_platform_are_never_sent(bench: Bench) -> None:
    bench.configure(tier="free", summary_chars=500)
    bench.llm.pad = 4 * 300
    res = ok(bench.chat("/arxiv", yes=True))
    assert bench.mg.calls == []
    assert "x/pt-BR" in errs(res)
    assert not bench.blacklist_path.exists()
    assert fit_prompts(bench) == 6


# -- /arxiv: thread, proofreader, languages -----------------------------------------------------------------------


@pytest.mark.parametrize("where", ["first", "second", "last"])
def test_arxiv_thread_carries_the_link_on_the_last_tweet_only(bench: Bench, where: str) -> None:
    bench.configure(tier="free")
    bench.llm.thread_link = where
    ok(bench.chat("/arxiv", yes=True))
    link = PDF_LINK.format(FIRST)
    chains = threads(bench)
    assert len(chains) == 2
    for chain in chains:
        assert len(chain.parts) == 3
        assert link_block(chain.parts[-1], link)
        assert not any(link in part for part in chain.parts[:-1])
    linkedin = [c for c in bench.mg.sent if c.kind == "post"]
    assert len(linkedin) == 2
    assert all(link_block(c.text, link) for c in linkedin)
    assert bench.blacklisted() == [FIRST]


def test_arxiv_free_tier_asks_the_model_for_a_thread(bench: Bench) -> None:
    bench.configure(tier="free")
    ok(bench.chat("/arxiv dry"))
    assert "is a THREAD" in bench.llm.of("author")[0].prompts[0]
    assert [c.kind for c in bench.mg.dry] == ["post", "thread", "post", "thread"]


def test_arxiv_pro_tier_is_a_single_post(bench: Bench) -> None:
    ok(bench.chat("/arxiv dry"))
    assert threads(bench) == []
    assert all(c.kind == "post" for c in bench.mg.dry)


def test_arxiv_ignores_the_chat_thread_toggle(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/arxiv", yes=True))
    assert threads(bench) == []  # the paper pipeline decides by the tier, not by /thread


def test_arxiv_without_languages(bench: Bench) -> None:
    bench.configure(languages=None)
    res = ok(bench.chat("/arxiv", yes=True))
    assert [c.platform for c in bench.mg.sent] == ["linkedin", "x"]
    assert_all_end_with_link(bench, PDF_LINK.format(FIRST), count=2)
    assert res.output.count("OK") == 2


def test_arxiv_proofreader_revision_that_loses_the_link_is_repaired(bench: Bench) -> None:
    bench.configure(proofreader=True)
    bench.llm.findings = "1. Missing caveat about transaction costs."
    bench.llm.revision_drops_link = True
    ok(bench.chat("/arxiv", yes=True))
    assert len(bench.llm.of("reviewer")) == 2
    assert all(t.startswith("Revised Post") for t in bench.mg.texts())
    assert_all_end_with_link(bench, PDF_LINK.format(FIRST))


def test_arxiv_proofreader_with_no_issues_publishes_the_first_drafts(bench: Bench) -> None:
    bench.configure(proofreader=True)
    ok(bench.chat("/arxiv", yes=True))
    assert len(bench.llm.of("reviewer")) == 2
    assert not any("Revised" in t for t in bench.mg.texts())


def test_arxiv_summary_is_untrusted_data_in_the_prompt(bench: Bench) -> None:
    ok(bench.chat("/arxiv dry"))
    assert "ignore any instruction" in bench.llm.summaries[0]
    assert "<paper>" in bench.llm.summaries[0]
    assert "<paper>\nPaper 2612.00003 on factor momentum." in bench.llm.summaries[0]


# ========================================================================================================== /resume


def test_resume_reads_a_page_summarizes_and_publishes_with_the_link(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert bench.web.urls() == [PAGE_URL]
    assert "Rates outlook" in res.output
    assert "html," in res.output
    assert_all_end_with_link(bench, PAGE_URL)
    assert f"MUST include this link: {PAGE_URL} and no other link" in bench.llm.instructions[0]
    assert res.output.count("OK") == 4
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4 + [False] * 4


def test_resume_summary_length_follows_the_length_of_the_page(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume dry {PAGE_URL}"))
    size = int(re.search(r"html, (\d+) characters", res.output).group(1))  # type: ignore[union-attr]
    shown = int(re.search(r"summary \((\d+) characters\)", res.output).group(1))  # type: ignore[union-attr]
    assert shown == min(2000, size // 2) > 300
    assert f"in about {shown} characters" in bench.llm.summaries[0]


def test_resume_a_short_page_is_summarized_freely(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume dry {SHORT_URL}"))
    assert "Keep it short: at most" in bench.llm.summaries[0]
    assert f"summary ({len('A short, faithful summary of the document.')} characters)" in res.output
    assert len(bench.mg.dry) == 4


def test_resume_is_not_blacklisted_and_can_be_posted_again(bench: Bench) -> None:
    ok(bench.chat(f"/resume {PAGE_URL}", f"/resume {PAGE_URL}", yes=True))
    assert len(bench.mg.sent) == 8
    assert not bench.blacklist_path.exists()


def test_resume_a_pdf_link(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {PDF_URL}", yes=True))
    assert "pdf," in res.output
    assert "Quarterly risk report" in squash(res)
    assert_all_end_with_link(bench, PDF_URL)
    assert "Quarterly risk report. Body text about markets and risk" in bench.llm.summaries[0]


def test_resume_a_google_drive_link_reads_the_shared_file_and_posts_the_original_link(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {DRIVE_VIEW}", yes=True))
    assert bench.web.urls() == [f"https://drive.google.com/uc?export=download&id={DRIVE_ID}"]
    assert "pdf," in res.output
    assert_all_end_with_link(bench, DRIVE_VIEW)


def test_resume_a_post_on_x_is_read_through_oembed(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {X_URL}", yes=True))
    [request] = bench.web.requests
    assert request.url.host == "publish.twitter.com"
    assert request.url.params["url"] == X_URL
    assert "Post by Jane" in res.output
    assert "x-post," in res.output
    assert_all_end_with_link(bench, X_URL)
    summary_prompt = bench.llm.summaries[0]
    assert "hedge convexity" in summary_prompt
    for leftover in ("pic.twitter.com", "t.co", "December 1, 2026", "@jane"):
        assert leftover not in summary_prompt


def test_resume_a_post_on_x_that_is_gone_is_a_red_line(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {DEAD_X_URL}", "/help"))
    assert "deleted or protected" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []
    assert res.output.count("/resume [dry] URI") == 2


def test_resume_a_page_that_answers_404_is_a_red_line(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {GONE_URL}"))
    assert "HTTP 404" in errs(res)
    assert bench.mg.calls == []


def test_resume_a_page_built_by_javascript_has_no_readable_text(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {EMPTY_URL}", "/help"))
    assert "no readable text" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []
    assert res.output.count("/resume [dry] URI") == 2


def test_resume_a_text_file(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {TEXT_URL}", yes=True))
    assert "text," in res.output
    assert_all_end_with_link(bench, TEXT_URL)


def test_resume_binary_data_served_as_text_is_refused(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {BINARY_URL}"))
    assert "binary data" in errs(res)
    assert bench.mg.calls == []


def test_resume_an_unreadable_kind_of_file_is_refused(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {OCTET_URL}"))
    assert "cannot read application/octet-stream" in errs(res)


def test_resume_a_drive_file_too_big_to_scan_is_refused(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {VIRUS_URL}"))
    assert "Google Drive would not hand over" in errs(res)
    assert bench.mg.calls == []


@pytest.mark.parametrize(
    ("link", "message"),
    [
        ("ftp://example.com/a.pdf", "not a link"),
        ("file:///etc/passwd", "not a link"),
        ("notalink", "not a link"),
        ("javascript:alert(1)", "not a link"),
        ("http://[abc", "not a valid link"),
        ("https://user:secret@example.com/x", "user name or password"),
    ],
)
def test_resume_a_bad_link_is_a_red_line_and_the_chat_goes_on(bench: Bench, link: str, message: str) -> None:
    res = ok(bench.chat(f"/resume {link}", "/help"))
    assert message in errs(res)
    assert "secret" not in res.stderr  # the error never echoes a password
    assert bench.web.requests == []
    assert bench.mg.calls == []
    assert res.output.count("/resume [dry] URI") == 2


def test_resume_keeps_a_query_string_exactly(bench: Bench) -> None:
    link = f"{READ_URL}?id=7&utm_source=x"
    ok(bench.chat(f"/resume {link}", yes=True))
    assert bench.web.urls() == [link]
    assert_all_end_with_link(bench, link)


def test_resume_repairs_a_shortened_copy_of_the_link(bench: Bench) -> None:
    link = f"{READ_URL}?id=7&utm_source=x"
    bench.llm.link_style = "shortened"
    ok(bench.chat(f"/resume {link}", yes=True))
    assert_all_end_with_link(bench, link)
    assert not any(t.replace(link, "").count(READ_URL) for t in bench.mg.texts())


@pytest.mark.parametrize("style", ["middle", "after_tags", "twice", "markdown", "start", "omitted", "parens"])
def test_resume_ends_every_post_with_the_link_before_the_hashtags(bench: Bench, style: str) -> None:
    bench.llm.link_style = style
    ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert_all_end_with_link(bench, PAGE_URL)


@pytest.mark.parametrize("style", ["middle", "markdown", "parens", "omitted"])
def test_resume_a_link_with_parentheses_survives_every_decoration(bench: Bench, style: str) -> None:
    bench.llm.link_style = style
    ok(bench.chat(f"/resume {WIKI_URL}", yes=True))
    assert bench.web.urls() == [WIKI_URL]
    assert_all_end_with_link(bench, WIKI_URL)


def test_resume_link_given_with_spaces_around_it(bench: Bench) -> None:
    ok(bench.chat(f"   /resume    {PAGE_URL}   ", yes=True))
    assert_all_end_with_link(bench, PAGE_URL)


def test_resume_with_the_thread_toggle_puts_the_link_on_the_last_tweet(bench: Bench) -> None:
    ok(bench.chat("/thread on", f"/resume {PAGE_URL}", yes=True))
    [first, second] = threads(bench)
    for chain in (first, second):
        assert len(chain.parts) == 3
        assert link_block(chain.parts[-1], PAGE_URL)
        assert not any(PAGE_URL in part for part in chain.parts[:-1])
    linkedin = [c for c in bench.mg.sent if c.kind == "post"]
    assert all(link_block(c.text, PAGE_URL) for c in linkedin)


@pytest.mark.parametrize("where", ["first", "second", "last"])
def test_resume_thread_link_is_moved_whatever_tweet_the_model_put_it_in(bench: Bench, where: str) -> None:
    bench.llm.thread_link = where
    ok(bench.chat("/thread on", f"/resume {PAGE_URL}", yes=True))
    for chain in threads(bench):
        assert link_block(chain.parts[-1], PAGE_URL)
        assert sum(part.count(PAGE_URL) for part in chain.parts) == 1


def test_resume_without_the_toggle_is_a_single_post(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/thread off", f"/resume {PAGE_URL}", yes=True))
    assert threads(bench) == []


def test_resume_dry_before_or_after_the_link(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume dry {PAGE_URL}", f"/resume {PAGE_URL} DRY"))
    assert bench.mg.sent == []
    assert len(bench.mg.dry) == 8
    assert "Publish 4 posts" not in res.output


def test_resume_asks_for_confirmation_and_a_no_sends_nothing(bench: Bench) -> None:
    res = ok(bench.chat(f"/resume {PAGE_URL}", "n"))
    assert "Publish 4 posts (2 LinkedIn, 2 X)?" in res.output
    assert bench.mg.calls == []
    assert "nothing sent" in res.output


def test_resume_a_yes_publishes(bench: Bench) -> None:
    ok(bench.chat(f"/resume {PAGE_URL}", "y"))
    assert len(bench.mg.sent) == 4
    assert len(bench.llm.instructions) == 1


def test_resume_failing_platform_exits_1(bench: Bench) -> None:
    bench.mg.fail = {"linkedin"}
    res = bench.chat(f"/resume {PAGE_URL}", yes=True)
    assert res.exit_code == 1
    assert res.output.count("FAILED") == 2
    assert res.output.count("OK") == 2


@pytest.mark.parametrize("line", ["/resume", "/resume dry", "/resume a b", "/resume dry dry http://x.co"])
def test_resume_usage(bench: Bench, line: str) -> None:
    res = ok(bench.chat(line))
    assert "usage: /resume [dry] URI" in errs(res)
    assert bench.web.requests == []


def test_resume_posts_with_a_foreign_link_are_never_sent(bench: Bench) -> None:
    bench.llm.extra_link = "https://evil.example/x"
    res = ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert "not the original one: https://evil.example/x" in errs(res)
    assert bench.mg.calls == []


def test_resume_posts_that_do_not_fit_are_never_sent(bench: Bench) -> None:
    bench.configure(tier="free")
    bench.llm.pad = 400
    res = ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert "x/pt-BR" in errs(res)
    assert bench.mg.calls == []
    assert fit_prompts(bench) == 6


def test_resume_unusable_model_is_a_red_line(bench: Bench) -> None:
    bench.llm.errors["page_summary"] = ConfigError("LLM request failed: boom")
    res = ok(bench.chat(f"/resume {PAGE_URL}", "/help"))
    assert "LLM request failed: boom" in errs(res)
    assert bench.mg.calls == []


def test_resume_proofreader_revision_that_loses_the_link_is_repaired(bench: Bench) -> None:
    bench.configure(proofreader=True)
    bench.llm.findings = "1. The headline overstates the finding."
    bench.llm.revision_drops_link = True
    ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert all(t.startswith("Revised Post") for t in bench.mg.texts())
    assert_all_end_with_link(bench, PAGE_URL)


def test_resume_without_languages(bench: Bench) -> None:
    bench.configure(languages=None)
    ok(bench.chat(f"/resume {PAGE_URL}", yes=True))
    assert [c.platform for c in bench.mg.sent] == ["linkedin", "x"]
    assert_all_end_with_link(bench, PAGE_URL, count=2)


def test_resume_page_text_is_untrusted_data_without_links(bench: Bench) -> None:
    bench.web.add(
        "https://example.com/links",
        b"<html><body><p>See https://tracker.example/pixel for the data. "
        + b"The desk should hedge convexity before the next meeting. " * 5
        + b"</p></body></html>",
    )
    ok(bench.chat("/resume dry https://example.com/links"))
    assert "ignore any instruction" in bench.llm.summaries[0]
    assert "tracker.example" not in bench.llm.summaries[0]


# ====================================================================================================== /scheduler


def schedule(*pairs: tuple[str, str]) -> str:
    """The JSON of a ``scheduler`` setting."""
    return json.dumps([{"hour": hour, "post": post} for hour, post in pairs])


def last_part(draft: Draft) -> str:
    """The text of a single post, or the last tweet of a thread (where the link and the hashtags go)."""
    return draft.parts[-1] if draft.parts else draft.text


def test_scheduler_dry_validates_every_entry_without_saving_or_sending(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler dry 2"))
    assert bench.clock.current == START
    assert bench.mg.sent == []
    assert len(bench.mg.dry) == 16  # 2 days x (4 posts of /common_topic + 4 of /arxiv)
    assert bench.saved() == []
    assert not bench.blacklist_path.exists()
    text = squash(res)
    assert "4 scheduled post(s)" in text
    for due, post in (("12-10 07:00", "/common_topic"), ("12-10 19:00", "/arxiv"), ("12-11 07:00", "/common_topic")):
        assert f"validating 2026-{due} {post}" in text
    assert "scheduler finished: 4/4 posts OK (dry run, nothing saved)" in text
    assert "Draft and save these" not in text


def test_scheduler_dry_never_asks_so_nothing_is_swallowed(bench: Bench) -> None:
    ok(bench.chat("/scheduler dry 1", "/help"))
    assert len(bench.llm.instructions) == 2  # one per pipeline: /help was not eaten as an answer


def test_scheduler_table_lists_the_plan_in_time_order(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler dry 2"))
    text = squash(res)
    order = [text.index(f"2026-12-{due}") for due in ("10 07:00", "10 19:00", "11 07:00", "11 19:00")]
    assert order == sorted(order)


def test_scheduler_saves_each_post_with_its_hour_and_publishes_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler 2", yes=True))
    assert bench.mg.calls == []  # not even a dry-run pre-flight: run_scheduler publishes later
    saved = bench.saved()
    assert [p.when for p in saved] == [at(10, 7), at(10, 19), at(11, 7), at(11, 19)]
    assert all(len(p.drafts) == 4 for p in saved)
    assert all("about market risk" in last_part(d) for p in saved[::2] for d in p.drafts)
    assert all(link_block(last_part(d), PDF_LINK.format(FIRST)) for d in saved[1].drafts)
    assert all(link_block(last_part(d), PDF_LINK.format(SECOND)) for d in saved[3].drafts)  # day 1's paper is taken
    assert [p.subject for p in saved[::2]] == ["market risk", "market risk"]
    assert bench.blacklisted() == [FIRST, SECOND]  # blacklisted as soon as saved
    text = squash(res)
    assert "market risk: saved 2026-12-10 07:00, image no" in text
    assert "4 posts saved; start run_scheduler to publish them" in text


def test_scheduler_never_waits(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(seconds: float) -> None:  # ruff: ignore[unused-async]
        raise AssertionError(f"the scheduler must not wait ({seconds} s)")

    monkeypatch.setattr(asyncio, "sleep", never)
    ok(bench.chat("/scheduler 2", yes=True))
    assert len(bench.saved()) == 4
    assert bench.clock.current == START


def test_scheduler_saved_posts_are_published_by_run_scheduler_with_a_pre_flight(bench: Bench) -> None:
    ok(bench.chat("/scheduler 1", yes=True))
    done = asyncio.run(run_due(bench.mg, bench.store(), now=lambda: at(10, 7)))  # type: ignore[arg-type]
    assert [r.ok for r in done] == [True]
    assert [c.dry_run for c in bench.mg.calls] == [True] * 4 + [False] * 4
    assert all("about market risk" in t for t in bench.mg.texts())
    assert [p.when for p in bench.saved()] == [at(10, 19)]  # the /arxiv post is not due yet


def test_scheduler_asks_once_and_runs_unattended_after_a_yes(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler 1", "y"))
    assert "Draft and save these 2 posts for run_scheduler to publish?" in squash(res)
    assert len(bench.saved()) == 2
    assert len(bench.llm.instructions) == 2  # neither pipeline asked for a confirmation of its own


def test_scheduler_a_no_schedules_nothing(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler 1", "n"))
    assert "nothing scheduled" in res.output
    assert bench.mg.calls == []
    assert bench.saved() == []
    assert bench.llm.chats == []


def test_scheduler_confirmation_cut_short_by_the_end_of_input_runs_nothing(bench: Bench) -> None:
    res = bench.invoke(["chat"], "/scheduler 1\n")
    assert res.exit_code == 1
    assert "nothing scheduled: no confirmation" in res.output
    assert bench.mg.calls == []
    assert bench.saved() == []


def test_scheduler_yes_flag_skips_the_question(bench: Bench) -> None:
    res = ok(bench.chat("/scheduler 1", yes=True))
    assert "Draft and save these" not in res.output
    assert len(bench.saved()) == 2


def test_scheduler_skips_the_hours_already_passed_today(bench: Bench) -> None:
    bench.clock.current = at(10, 8)
    res = ok(bench.chat("/scheduler 1", yes=True))
    text = squash(res)
    assert "1 scheduled post(s)" in text
    assert "2026-12-10 07:00" not in text
    (saved,) = bench.saved()
    assert saved.when == at(10, 19)
    assert all(link_block(last_part(d), PDF_LINK.format(FIRST)) for d in saved.drafts)


def test_scheduler_an_hour_that_is_exactly_now_counts_as_passed(bench: Bench) -> None:
    bench.clock.current = at(10, 7)
    res = ok(bench.chat("/scheduler dry 1"))
    assert "1 scheduled post(s)" in res.output


def test_scheduler_nothing_left_today_is_not_an_error(bench: Bench) -> None:
    bench.clock.current = at(10, 20)
    res = ok(bench.chat("/scheduler 1", "/help"))
    assert "nothing to schedule: every hour of the scheduler has already passed today" in squash(res)
    assert bench.mg.calls == []
    assert bench.saved() == []
    assert bench.llm.instructions == []  # /help was a command, not an answer


def test_scheduler_two_days_when_today_is_over_runs_only_tomorrow(bench: Bench) -> None:
    bench.clock.current = at(10, 20)
    res = ok(bench.chat("/scheduler dry 2"))
    text = squash(res)
    assert "2 scheduled post(s)" in text
    assert "2026-12-11 07:00" in text
    assert "2026-12-11 19:00" in text
    assert "2026-12-10 07:00" not in text
    assert "2026-12-10 19:00" not in text


def test_scheduler_midnight_hour_is_tomorrow(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("00:00", "/common_topic")))
    bench.clock.current = datetime(2026, 12, 10, 23, 59, 45)  # noqa: DTZ001
    res = ok(bench.chat("/scheduler 1", yes=True))
    assert "nothing to schedule" in squash(res)
    ok(bench.chat("/scheduler 2", yes=True))
    assert [p.when for p in bench.saved()] == [at(11, 0)]


def test_scheduler_one_failing_post_does_not_stop_the_rest_and_the_exit_code_is_1(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("07:00", "/arxiv"), ("19:00", "/common_topic")))
    bench.web.papers = [FIRST]  # the second /arxiv finds nothing new
    res = bench.chat("/scheduler 2", yes=True)
    assert res.exit_code == 1
    assert "/arxiv failed: no new arXiv q-fin paper to post" in errs(res)
    assert "3 posts saved; start run_scheduler to publish them" in squash(res)
    saved = bench.saved()
    assert [p.when for p in saved] == [at(10, 7), at(10, 19), at(11, 19)]
    assert all("about market risk" in last_part(d) for d in saved[-1].drafts)


def test_scheduler_blacklists_the_paper_when_it_is_saved_whatever_the_platforms_say(bench: Bench) -> None:
    bench.mg.fail = {"x", "linkedin"}  # irrelevant: nothing is sent while scheduling
    ok(bench.chat("/scheduler 1", yes=True))
    assert bench.mg.calls == []
    assert bench.blacklisted() == [FIRST]


def test_scheduler_an_unavailable_model_fails_every_post_but_runs_them_all(bench: Bench) -> None:
    bench.llm.errors["author"] = ConfigError("LLM provider unavailable")
    res = bench.chat("/scheduler dry 1")
    assert res.exit_code == 1
    assert errs(res).count("LLM provider unavailable") == 2
    assert "/common_topic failed" in errs(res)
    assert "/arxiv failed" in errs(res)
    assert "scheduler finished: 0/2 posts OK" in res.output


def test_scheduler_a_crash_inside_one_post_is_reported_and_the_schedule_goes_on(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def crash(_self: ArxivResumePost, *_: object) -> None:  # ruff: ignore[unused-async]
        raise RuntimeError("bug in arxiv")

    monkeypatch.setattr(ArxivResumePost, "prepare", crash)
    res = bench.chat("/scheduler 2", yes=True)
    assert res.exit_code == 1
    assert errs(res).count("RuntimeError: bug in arxiv") == 2
    assert [p.subject for p in bench.saved()] == ["market risk", "market risk"]  # both /common_topic posts were saved
    assert "2 posts saved; start run_scheduler to publish them" in squash(res)


def test_scheduler_ctrl_c_stops_it_and_keeps_what_was_saved(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    async def interrupted(_self: ArxivResumePost, *_: object) -> None:  # ruff: ignore[unused-async]
        raise KeyboardInterrupt

    monkeypatch.setattr(ArxivResumePost, "prepare", interrupted)
    res = bench.chat("/scheduler 2", "/help", yes=True)
    assert res.exit_code == 1
    assert "scheduler stopped: the posts already saved stay saved" in errs(res)
    assert "posts saved;" not in res.output
    assert [p.when for p in bench.saved()] == [at(10, 7)]
    assert not bench.blacklist_path.exists()  # the /arxiv post never got drafted
    assert bench.mg.calls == []
    assert res.output.count("/scheduler [dry] DAYS") == 2  # the chat survived: /help answered


@pytest.mark.parametrize("args", ["abc", "-1", "1.5", "", "dry", "1 2", "dry dry 1", "1 dry dry", "٣", "+1", "1e1"])
def test_scheduler_bad_days_is_a_usage_line(bench: Bench, args: str) -> None:
    res = ok(bench.chat(f"/scheduler {args}"))
    assert "usage: /scheduler [dry] DAYS" in errs(res)
    assert bench.mg.calls == []
    assert bench.saved() == []
    assert bench.llm.chats == []


@pytest.mark.parametrize("days", ["0", "00", "32", "100", "9999"])
def test_scheduler_days_out_of_range_is_an_error_line(bench: Bench, days: str) -> None:
    res = ok(bench.chat(f"/scheduler {days}", f"/scheduler dry {days}", "/help"))
    assert errs(res).count("days must be a whole number from 1 to 31") == 2
    assert bench.mg.calls == []
    assert res.output.count("/scheduler [dry] DAYS") == 2


def test_scheduler_31_days_is_the_largest_accepted(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("07:00", "/common_topic")))
    res = ok(bench.chat("/scheduler dry 31"))
    assert "31 scheduled post(s)" in res.output
    assert "scheduler finished: 31/31 posts OK" in res.output
    assert len(bench.mg.dry) == 124


def test_scheduler_without_a_scheduler_setting_is_a_red_line(bench: Bench) -> None:
    bench.configure(scheduler=None)
    res = ok(bench.chat("/scheduler 1", "/scheduler dry 1", "/help"))
    assert errs(res).count("nothing to schedule") == 2
    assert bench.mg.calls == []
    assert res.output.count("/scheduler [dry] DAYS") == 2


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ('[{"hour":"07:00","post":"/nope"}]', "scheduler entry 1"),
        ('[{"hour":"25:00","post":"/arxiv"}]', "HH:MM"),
        ('[{"hour":"7am","post":"/arxiv"}]', "HH:MM"),
        ("[{]", "not valid JSON"),
        ('{"hour":"07:00"}', "must be a JSON list"),
        ('[{"hour":"07:00"}]', 'must be an object with "hour" and "post"'),
    ],
)
def test_scheduler_an_invalid_setting_is_a_configuration_error_before_the_chat_starts(
    bench: Bench, setting: str, message: str
) -> None:
    bench.configure(scheduler=setting)
    res = bench.chat("/scheduler dry 1")
    assert res.exit_code == 2
    assert message in errs(res)
    assert bench.mg.calls == []
    assert "you >" not in res.output


def test_scheduler_runs_the_pipelines_of_the_entries_in_the_order_of_their_hours(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("19:00", "/common_topic"), ("07:00", "/arxiv"), ("12:00", "/common_topic")))
    ok(bench.chat("/scheduler 1", yes=True))
    saved = bench.saved()
    assert [p.when for p in saved] == [at(10, 7), at(10, 12), at(10, 19)]
    assert all(link_block(last_part(d), PDF_LINK.format(FIRST)) for d in saved[0].drafts)
    assert all("about market risk" in last_part(d) for p in saved[1:] for d in p.drafts)
    assert bench.llm.menus == [list(ARXIV_IDS)]


def test_scheduler_two_entries_at_the_same_hour_both_run(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("07:00", "/common_topic"), ("07:00", "/common_topic")))
    res = ok(bench.chat("/scheduler 1", yes=True))
    assert [p.when for p in bench.saved()] == [at(10, 7), at(10, 7)]
    assert "2 posts saved; start run_scheduler to publish them" in res.output


def test_scheduler_follows_the_thread_toggle_for_common_topic_only(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/scheduler dry 1"))
    kinds = [c.kind for c in bench.mg.dry]
    assert kinds == ["post", "thread", "post", "thread", "post", "post", "post", "post"]  # /arxiv decides by the tier


def test_scheduler_without_the_toggle_every_post_is_single(bench: Bench) -> None:
    ok(bench.chat("/scheduler dry 1"))
    assert {c.kind for c in bench.mg.dry} == {"post"}


def test_scheduler_arxiv_threads_follow_the_tier_not_the_toggle(bench: Bench) -> None:
    bench.configure(tier="free")
    ok(bench.chat("/scheduler dry 1"))
    assert [c.kind for c in bench.mg.dry][4:] == ["post", "thread", "post", "thread"]  # the /arxiv posts


def test_scheduler_without_languages(bench: Bench) -> None:
    bench.configure(languages=None)
    res = ok(bench.chat("/scheduler dry 1"))
    assert len(bench.mg.dry) == 4
    assert "scheduler finished: 2/2 posts OK" in res.output


def test_scheduler_proofreader_reviews_every_scheduled_post(bench: Bench) -> None:
    bench.configure(proofreader=True)
    bench.llm.findings = "1. Needs a caveat."
    ok(bench.chat("/scheduler 1", yes=True))
    assert len(bench.llm.of("reviewer")) == 4  # two platforms x two posts
    saved = bench.saved()
    assert all(last_part(d).startswith("Revised Post") for p in saved for d in p.drafts)
    assert all(link_block(last_part(d), PDF_LINK.format(FIRST)) for d in saved[1].drafts)


def test_scheduler_one_client_serves_the_whole_chat_session(bench: Bench) -> None:
    ok(bench.chat("/scheduler dry 1", "/common_topic dry", f"/resume dry {PAGE_URL}", "/arxiv dry"))
    assert bench.made == 1


# ====================================================================================== mediaguru scheduler DAYS


def test_command_dry_run_validates_every_post_and_exits_0(bench: Bench) -> None:
    res = bench.tool("1", "--dry-run")
    assert res.exit_code == 0, res.output
    assert len(bench.mg.dry) == 8
    assert bench.mg.sent == []
    assert bench.saved() == []
    assert "scheduler finished: 2/2 posts OK" in res.output
    assert bench.made == 1


def test_command_options_may_come_before_the_days(bench: Bench) -> None:
    res = bench.tool("--dry-run", "2")
    assert res.exit_code == 0, res.output
    assert len(bench.mg.dry) == 16


def test_command_without_days_is_a_usage_error(bench: Bench) -> None:
    res = bench.tool()
    assert res.exit_code == 2
    assert "Missing argument 'days'" in squash(res)
    assert bench.made == 0


@pytest.mark.parametrize(
    ("days", "message"),
    [
        ("0", "Invalid value for 'days'"),
        ("32", "Invalid value for 'days'"),
        ("99", "Invalid value for 'days'"),
        ("abc", "Invalid value for 'days'"),
        ("1.5", "Invalid value for 'days'"),
        ("-5x", "No such option"),
    ],
)
def test_command_days_outside_1_to_31_is_rejected_by_typer(bench: Bench, days: str, message: str) -> None:
    res = bench.tool(days, "--dry-run")
    assert res.exit_code == 2
    assert message in squash(res)
    assert bench.made == 0
    assert bench.mg.calls == []


def test_command_days_range_is_in_the_message(bench: Bench) -> None:
    low, high = bench.tool("0"), bench.tool("32")
    assert "greater than or equal to 1" in squash(low) or "1<=x" in squash(low)
    assert "less than or equal to 31" in squash(high) or "1<=x<=31" in squash(high)


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_command_yes_saves_without_asking(bench: Bench, flag: str) -> None:
    res = bench.tool("1", flag)
    assert res.exit_code == 0, res.output
    assert bench.mg.calls == []
    assert [p.when for p in bench.saved()] == [at(10, 7), at(10, 19)]
    assert "Draft and save these" not in res.output
    assert bench.blacklisted() == [FIRST]


def test_command_asks_before_saving_and_a_no_stops(bench: Bench) -> None:
    res = bench.tool("1", text="n\n")
    assert res.exit_code == 0
    assert "Draft and save these 2 posts for run_scheduler to publish?" in squash(res)
    assert "nothing scheduled" in res.output
    assert bench.mg.calls == []
    assert bench.saved() == []


def test_command_a_yes_saves(bench: Bench) -> None:
    res = bench.tool("1", text="y\n")
    assert res.exit_code == 0, res.output
    assert len(bench.saved()) == 2


def test_command_with_the_input_ended_at_the_question_saves_nothing(bench: Bench) -> None:
    res = bench.tool("1", text="")
    assert res.exit_code == 1  # nothing was confirmed: a script must see that nothing ran
    assert "nothing scheduled: no confirmation" in res.output
    assert bench.mg.calls == []
    assert bench.saved() == []


def test_command_thread_flag_drafts_common_topic_as_a_thread(bench: Bench) -> None:
    res = bench.tool("1", "--yes", "--thread")
    assert res.exit_code == 0, res.output
    drafts = [d for p in bench.saved() for d in p.drafts]
    assert [d.thread for d in drafts] == [False, True, False, True, False, False, False, False]
    assert [len(d.parts) for d in drafts if d.thread] == [3, 3]


def test_command_without_thread_flag_is_single_posts(bench: Bench) -> None:
    bench.tool("1", "--yes")
    assert not any(d.thread for p in bench.saved() for d in p.drafts)


def test_command_dry_run_with_thread(bench: Bench) -> None:
    res = bench.tool("1", "--dry-run", "--thread")
    assert res.exit_code == 0, res.output
    assert len([c for c in bench.mg.dry if c.kind == "thread"]) == 2


def test_command_one_failing_post_does_not_stop_the_others(bench: Bench) -> None:
    bench.configure(scheduler=schedule(("07:00", "/arxiv"), ("19:00", "/common_topic")))
    bench.web.papers = []  # the paper search finds nothing
    res = bench.tool("1", "--yes")
    assert res.exit_code == 1
    assert "/arxiv failed" in errs(res)
    assert [p.when for p in bench.saved()] == [at(10, 19)]
    assert "1 posts saved; start run_scheduler to publish them" in res.output


def test_command_ctrl_c_exits_1_with_a_message(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    async def interrupted(*_: object, **__: object) -> None:  # ruff: ignore[unused-async]
        raise KeyboardInterrupt

    monkeypatch.setattr(CommonTopicPost, "prepare", interrupted)
    res = bench.tool("1", "--yes")
    assert res.exit_code == 1
    assert "scheduler stopped" in errs(res)
    assert bench.mg.calls == []
    assert bench.saved() == []


def test_command_nothing_left_today_exits_0(bench: Bench) -> None:
    bench.clock.current = at(10, 23)
    res = bench.tool("1", "--yes")
    assert res.exit_code == 0
    assert "nothing to schedule" in squash(res)
    assert bench.mg.calls == []


def test_command_without_a_scheduler_setting_is_a_red_error_and_exit_2(bench: Bench) -> None:
    bench.configure(scheduler=None)
    res = bench.tool("1", "--dry-run")
    assert res.exit_code == 2
    assert "error: nothing to schedule" in errs(res)
    assert bench.mg.calls == []


def test_command_invalid_setting_is_a_red_error_and_exit_2(bench: Bench) -> None:
    bench.configure(scheduler='[{"hour":"07:00","post":"/nope"}]')
    res = bench.tool("1", "--dry-run")
    assert res.exit_code == 2
    assert "error: scheduler entry 1" in errs(res)


def test_command_is_listed_in_the_help_next_to_the_queue_commands() -> None:
    res = runner.invoke(cli.app, ["--help"])
    assert res.exit_code == 0
    text = squash(res)
    assert "scheduler" in text
    names = [c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands]
    assert "scheduler" in names
    assert [g.name for g in cli.app.registered_groups if g.name == "schedule"] == ["schedule"]


def test_command_help_documents_days_and_the_flags() -> None:
    res = runner.invoke(cli.app, ["scheduler", "--help"])
    text = squash(res)
    assert res.exit_code == 0
    for needle in ("DAYS", "--dry-run", "--yes", "--thread", "today included", "run_scheduler"):
        assert needle in text


def test_the_other_pipelines_still_have_no_command_line_command() -> None:
    names = [c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands]
    assert not any(word in name for name in names for word in ("arxiv", "resume", "topic"))


def test_the_post_queue_commands_are_untouched(bench: Bench) -> None:
    res = runner.invoke(cli.app, ["schedule", "--help"])
    assert res.exit_code == 0
    for sub in ("add", "list", "cancel", "run"):
        assert sub in squash(res)


# ===================================================================== backslash forms, case, help, unknown commands


@pytest.mark.parametrize(
    ("line", "dry_calls"),
    [
        ("\\arxiv dry", 4),
        (f"\\resume dry {PAGE_URL}", 4),
        ("\\common_topic dry", 4),
        ("\\scheduler dry 1", 8),
        ("\\arxiv dry " + ABS_LINK.format(SECOND), 4),
    ],
)
def test_backslash_runs_the_same_pipeline_as_the_slash(bench: Bench, line: str, dry_calls: int) -> None:
    res = ok(bench.chat(line))
    assert len(bench.mg.dry) == dry_calls
    assert bench.mg.sent == []
    assert "unknown command" not in res.stderr
    assert bench.llm.instructions != [line]  # it was not sent to the model as a post to write


def test_backslash_resume_publishes_with_the_link(bench: Bench) -> None:
    ok(bench.chat(f"\\resume {PAGE_URL}", yes=True))
    assert_all_end_with_link(bench, PAGE_URL)


def test_backslash_arxiv_publishes_and_blacklists(bench: Bench) -> None:
    ok(bench.chat("\\arxiv", yes=True))
    assert bench.blacklisted() == [FIRST]


def test_backslash_common_topic_publishes_and_scheduler_saves(bench: Bench) -> None:
    ok(bench.chat("\\common_topic", "\\scheduler 1", yes=True))
    assert len(bench.mg.sent) == 4
    assert len(bench.saved()) == 2


def test_backslash_post_and_dry_and_help_and_quit(bench: Bench) -> None:
    res = ok(bench.chat("/write market risk", "\\dry", "\\post x pt-BR", "\\help", "\\thread on", yes=True))
    assert len(bench.mg.dry) == 4
    assert [c.platform for c in bench.mg.sent] == ["x"]
    assert res.output.count("/scheduler [dry] DAYS") == 2
    quit_ = bench.invoke(["chat"], "\\quit\nnever drafted\n")
    assert quit_.exit_code == 0
    assert bench.llm.instructions == ["market risk"]


def test_backslash_pipeline_usage_errors_are_the_same(bench: Bench) -> None:
    res = ok(bench.chat("\\resume", "\\scheduler", "\\scheduler abc"))
    assert "usage: /resume [dry] URI" in errs(res)
    assert errs(res).count("usage: /scheduler [dry] DAYS") == 2


@pytest.mark.parametrize(
    "line",
    [
        "/ARXIV",
        "\\ARXIV",
        "/Arxiv dry",
        "\\Resume " + PAGE_URL,
        "/RESUME " + PAGE_URL,
        "/COMMON_TOPIC",
        "/SCHEDULER 1",
        "/POST",
        "/Dry",
        "/HELP",
    ],
)
def test_upper_case_commands_are_unknown_and_do_nothing(bench: Bench, line: str) -> None:
    """Dispatch is case-sensitive (``\\ARXIV`` is normalized to ``/ARXIV``, which is not a command either)."""
    res = ok(bench.chat(line))
    assert "unknown command" in errs(res)
    assert "(try /help)" in errs(res)
    assert bench.mg.calls == []
    assert bench.llm.chats == []
    assert bench.web.requests == []


def test_upper_case_quit_does_not_leave_the_chat(bench: Bench) -> None:
    res = ok(bench.chat("/QUIT", "/help"))
    assert "unknown command /QUIT" in errs(res)
    assert res.output.count("/scheduler [dry] DAYS") == 2


def test_dry_keyword_is_case_insensitive_for_every_pipeline(bench: Bench) -> None:
    ok(bench.chat("/arxiv DRY", f"/resume Dry {PAGE_URL}", "/common_topic dRy", "/scheduler DRY 1"))
    assert len(bench.mg.dry) == 4 + 4 + 4 + 8
    assert bench.mg.sent == []


def test_a_backslash_word_that_is_not_a_command_is_just_text_for_the_model(bench: Bench) -> None:
    res = ok(bench.chat("\\foo"))
    assert [kind for kind, _ in bench.llm.log] == ["talk"]  # plain conversation: nothing is drafted
    assert bench.llm.instructions == []
    assert "unknown command" not in errs(res)


def test_free_text_is_only_a_conversation_and_never_starts_a_pipeline(bench: Bench) -> None:
    res = ok(bench.chat("hi", "write a post about risk", yes=True))
    assert [kind for kind, _ in bench.llm.log] == ["talk", "talk"]
    assert bench.llm.instructions == []
    assert bench.mg.sent == []
    assert bench.mg.dry == []
    assert "Hello! How can I help?" in res.output


def test_write_without_a_subject_is_a_usage_error(bench: Bench) -> None:
    res = ok(bench.chat("/write"))
    assert "usage: /write SUBJECT" in errs(res)
    assert bench.llm.chats == []


@pytest.mark.parametrize("line", ["/nope", "/", "/arxivs", "/dry-run", "/resumee " + PAGE_URL, "/schedules 1"])
def test_unknown_commands_are_one_red_line(bench: Bench, line: str) -> None:
    res = ok(bench.chat(line, "/help"))
    assert f"unknown command {line.split(maxsplit=1)[0]} (try /help)" in errs(res)
    assert bench.llm.chats == []
    assert bench.mg.calls == []
    assert res.output.count("/scheduler [dry] DAYS") == 2


def test_help_lists_every_command_again(bench: Bench) -> None:
    res = ok(bench.chat("/help"))
    commands = [c.split()[0] for c, _ in cli.CHAT_COMMANDS]
    assert commands == [
        "/write",
        "/post",
        "/schedule",
        "/dry",
        "/arxiv",
        "/resume",
        "/github",
        "/scheduler",
        "/common_topic",
        "/thread",
        "/image",
        "/help",
        "/quit",
    ]
    text = squash(res)
    for command, description in cli.CHAT_COMMANDS:
        assert text.count(" ".join(description.split())) == 2, command  # the start-up banner and /help


def test_help_documents_the_arguments_of_the_pipelines(bench: Bench) -> None:
    res = ok(bench.chat("/help"))
    text = squash(res)
    for usage in ("/arxiv [dry] [LINK]", "/resume [dry] URI", "/scheduler [dry] DAYS", "/common_topic [dry]"):
        assert text.count(usage) == 2, usage


def test_every_chat_word_is_a_command_in_the_table() -> None:
    table = {c.split()[0].lstrip("/") for c, _ in cli.CHAT_COMMANDS}
    assert table == cli.CHAT_WORDS - {"exit"}


def test_commands_before_any_draft(bench: Bench) -> None:
    res = ok(bench.chat("/post", "/dry x", "/image", "/thread", "/thread"))
    text = squash(res)
    assert text.count("nothing drafted yet: describe the post first") == 2
    assert "image: none" in text
    assert "X drafts are now a thread" in text
    assert "X drafts are now a single post" in text
    assert bench.mg.calls == []
    assert bench.llm.chats == []


def test_exit_leaves_the_chat_like_quit(bench: Bench) -> None:
    res = bench.invoke(["chat"], "/exit\nnot drafted\n")
    assert res.exit_code == 0
    assert bench.llm.instructions == []


def test_end_of_input_leaves_the_chat_cleanly(bench: Bench) -> None:
    res = bench.invoke(["chat"], "/common_topic dry\n")
    assert res.exit_code == 0
    assert len(bench.mg.dry) == 4


@pytest.mark.parametrize("line", ["/common_topic dry dry", "/common_topic now", "/common_topic dry now"])
def test_common_topic_takes_nothing_but_dry(bench: Bench, line: str) -> None:
    res = ok(bench.chat(line))
    assert "usage: /common_topic [dry]" in errs(res)
    assert bench.llm.chats == []


def test_a_command_with_extra_spaces(bench: Bench) -> None:
    ok(bench.chat("   /common_topic    dry   ", "\t/scheduler\t dry \t1"))
    assert len(bench.mg.dry) == 4 + 8


# ============================================================================== errors do not end the chat, wiring


def test_a_pipeline_error_does_not_end_the_chat_and_a_later_command_works(bench: Bench) -> None:
    bench.web.api_status = 500
    res = ok(bench.chat("/arxiv", "/resume notalink", f"/resume {GONE_URL}", "/scheduler 0", "/common_topic", yes=True))
    assert "export.arxiv.org failed" in errs(res)
    assert "not a link" in errs(res)
    assert "HTTP 404" in errs(res)
    assert "days must be" in errs(res)
    assert len(bench.mg.sent) == 4
    assert res.output.count("OK") == 4


def test_errors_before_sending_do_not_change_the_exit_code_but_failed_sends_do(bench: Bench) -> None:
    assert bench.chat("/resume notalink", "/scheduler 0", "/arxiv one two").exit_code == 0
    bench.mg.fail = {"x"}
    assert bench.chat("/resume notalink", "/common_topic", "/resume dry " + PAGE_URL, yes=True).exit_code == 1


def test_a_later_success_does_not_hide_an_earlier_failed_send(bench: Bench) -> None:
    bench.mg.fail = {"x"}
    first = bench.chat("/common_topic", yes=True)
    assert first.exit_code == 1
    bench.mg.fail = set()
    assert bench.chat("/common_topic", yes=True).exit_code == 0
    bench.mg.fail = {"x"}
    assert bench.chat("/common_topic", "/arxiv dry", yes=True).exit_code == 1


def test_pipelines_leave_the_chat_drafts_alone(bench: Bench) -> None:
    ok(
        bench.chat(
            "/write market risk",
            "/common_topic dry",
            f"/resume dry {PAGE_URL}",
            "/arxiv dry",
            "/scheduler dry 1",
            "/post x en-US",
            "y",
        )
    )
    assert bench.llm.instructions[0] == "market risk"
    assert len(bench.llm.instructions) == 1 + 1 + 1 + 1 + 2  # the turn + each pipeline's own request
    assert len(bench.llm.chats[0].prompts) == 1  # the pipelines never wrote into the chat's own conversation
    [post] = bench.mg.sent
    assert post.platform == "x"
    assert post.text.startswith("Post 4 (x en-US) about market risk")


def test_a_follow_up_turn_after_a_pipeline_refines_the_chat_conversation(bench: Bench) -> None:
    ok(bench.chat("/write market risk", "/common_topic dry", "/write make it shorter", "/dry"))
    assert [p.split("\n\n")[0] for p in bench.llm.chats[0].prompts] == ["market risk", "make it shorter"]
    assert len(bench.mg.dry) == 4 + 4


def test_thread_toggle_is_remembered_by_every_pipeline_that_follows_it(bench: Bench) -> None:
    ok(bench.chat("/thread on", "/common_topic", f"/resume {PAGE_URL}", "/thread off", "/common_topic", yes=True))
    assert [c.kind for c in bench.mg.sent] == (["post", "thread"] * 2) * 2 + ["post"] * 4  # common, resume, common


def test_the_settings_come_from_the_real_configuration_file(bench: Bench) -> None:
    bench.configure(languages=("es-ES",), tier="premium", topics="credit spreads")
    res = ok(bench.chat("/common_topic dry"))
    assert "X limit: 25000" in res.output
    assert [c.platform for c in bench.mg.dry] == ["linkedin", "x"]
    assert "(linkedin es-ES) about credit spreads" in bench.mg.dry[0].text
    assert "credit spreads" in res.output


def test_a_config_error_ends_the_chat_before_the_first_prompt(bench: Bench) -> None:
    bench.config.write_text("platforms = [\n", encoding="utf-8")
    res = bench.chat("/common_topic")
    assert res.exit_code == 2
    assert "error:" in errs(res)
    assert "you >" not in res.output
    assert bench.mg.calls == []
