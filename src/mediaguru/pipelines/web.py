"""Reading things off the web, shared by the pipelines: a size-capped GET, Google Drive links, PDF and HTML text."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path
from typing import Any

import httpx

from mediaguru.errors import ConfigError
from mediaguru.http import RETRY_STATUS

logger = logging.getLogger(__name__)

USER_AGENT = "mediaguru/1 (+https://github.com/fortalbrz/mediaguru)"
DRIVE_DOWNLOAD = "https://drive.google.com/uc?export=download&id={id}"
DRIVE_ID = re.compile(r"drive\.google\.com/(?:file/d/|open\?(?:[^#]*&)?id=|uc\?(?:[^#]*&)?id=)([A-Za-z0-9_-]{10,})")
_ALWAYS_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
_LAYOUT = frozenset({"nav", "footer", "aside"})  # page furniture, left out unless that leaves (almost) nothing
_BLOCKS = frozenset(
    {"p", "div", "br", "li", "ul", "ol", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "blockquote"}
)
MAX_MARKUP = 5_000_000  # characters of HTML handed to the parser
MAX_TITLE = 300
MAX_SKIP_DEPTH = 100
MAX_PDF_PAGES = 300
MIN_TEXT = 80  # a page with less text than this gets its meta description added
_CHARSET = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Page:
    """One downloaded document.

    Attributes:
        body: The bytes.
        content_type: The ``Content-Type`` header, lower-cased and without parameters ("" when absent).
        charset: The charset the server declared ("" when it did not).
    """

    body: bytes
    content_type: str = ""
    charset: str = ""


def drive_download_url(link: str) -> str | None:
    """The direct-download address of a Google Drive file link (``/file/d/<id>/view``, ``open?id=``...), or None."""
    m = DRIVE_ID.search(link)
    return DRIVE_DOWNLOAD.format(id=m.group(1)) if m else None


async def refuse_private(request: httpx.Request) -> None:
    """``httpx`` request hook: refuse an address that is not public (loopback, private, link-local, metadata...).

    It runs for every request including each redirect hop, so a public page cannot bounce the reader to an intranet.

    Raises:
        ConfigError: The host resolves to a non-public address.
    """  # ruff: ignore[docstring-extraneous-exception]
    host = request.url.host
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:  # does not resolve: the request itself will fail with a proper error
        return
    for info in infos:
        address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if not address.is_global:
            raise ConfigError(f"refusing to read {host}: it is not a public address")  # noqa: TRY003


async def _read_capped(resp: httpx.Response, cap: int) -> bytes:
    """The streamed body of ``resp``, aborting as soon as it is larger than ``cap``."""
    declared = resp.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise ConfigError(f"{resp.url.host} body is too large ({declared} bytes, limit {cap})")  # noqa: TRY003
    body = bytearray()
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > cap:
            raise ConfigError(f"{resp.url.host} body is larger than {cap} bytes")  # noqa: TRY003
    return bytes(body)


async def _get_once(http: httpx.AsyncClient, url: str, cap: int, params: dict[str, Any] | None) -> Page | None:
    """One GET: the page, or None for a retryable status (429/5xx)."""
    async with http.stream("GET", url, params=params) as resp:
        if resp.status_code in RETRY_STATUS:
            return None
        if resp.status_code >= 400:  # noqa: PLR2004
            raise ConfigError(f"GET {resp.url.host} answered HTTP {resp.status_code}")  # noqa: TRY003
        header = resp.headers.get("content-type", "")
        content_type = header.split(";", 1)[0].strip().lower()
        return Page(await _read_capped(resp, cap), content_type, resp.charset_encoding or "")


async def fetch_page(
    http: httpx.AsyncClient, url: str, *, cap: int, retries: int = 2, params: dict[str, Any] | None = None
) -> Page:
    """GET ``url``, refusing (and aborting the transfer) as soon as the body exceeds ``cap`` bytes.

    Args:
        http: HTTP client.
        url: Absolute URL.
        cap: Maximum body size in bytes (checked against ``Content-Length`` and while streaming).
        retries: Extra attempts for network errors and 429/5xx answers.
        params: Query parameters.

    Returns:
        The body with its content type.

    Raises:
        ConfigError: Network failure, a non-success status or a body larger than ``cap``.
    """
    failure = "retryable status"
    for attempt in range(retries + 1):
        try:
            page = await _get_once(http, url, cap, params)
        except httpx.InvalidURL as exc:
            raise ConfigError(f"not a usable address: {exc}") from exc  # noqa: TRY003
        except httpx.HTTPError as exc:
            failure = type(exc).__name__
        else:
            if page is not None:
                return page
            failure = "HTTP 429/5xx"
        if attempt < retries:
            logger.info("request failed (%s); retrying", failure)
            await asyncio.sleep(min(2.0**attempt, 8.0))
    raise ConfigError(f"GET {httpx.URL(url).host} failed: {failure}")  # noqa: TRY003


async def fetch(
    http: httpx.AsyncClient, url: str, *, cap: int, retries: int = 2, params: dict[str, Any] | None = None
) -> bytes:
    """:func:`fetch_page` without the content type: just the body bytes."""
    return (await fetch_page(http, url, cap=cap, retries=retries, params=params)).body


def pdf_text(source: Path | bytes, *, limit: int) -> str:
    """The text of a PDF, whitespace-normalized and cut to ``limit`` characters.

    Args:
        source: A PDF file, or its bytes.
        limit: Stop reading pages once this many characters were collected.

    Returns:
        The text (empty when the PDF has no extractable text).

    Raises:
        ConfigError: ``pypdf`` is not installed or the file cannot be read.
    """
    try:
        from pypdf import PdfReader  # noqa: PLC0415
        from pypdf.errors import PyPdfError  # noqa: PLC0415
    except ImportError as exc:
        raise ConfigError('reading PDFs needs pypdf: pip install "mediaguru[arxiv]"') from exc  # noqa: TRY003
    parts: list[str] = []
    size = 0
    try:
        for page in islice(
            PdfReader(io.BytesIO(source) if isinstance(source, bytes) else str(source)).pages, MAX_PDF_PAGES
        ):
            text = " ".join((page.extract_text() or "").split())
            parts.append(text)
            size += len(text)
            if size >= limit:
                break
    except (PyPdfError, OSError, ValueError) as exc:
        raise ConfigError(f"cannot read the PDF: {exc}") from exc  # noqa: TRY003
    except Exception as exc:  # noqa: BLE001  (a crafted PDF can make pypdf raise almost anything)
        raise ConfigError(f"cannot read the PDF: {type(exc).__name__}") from exc  # noqa: TRY003
    return " ".join(parts)[:limit]


class _Reader(HTMLParser):
    """Collects the visible text of a page and its title (scripts, styles and, optionally, menus are left out)."""

    def __init__(self, *, skip_layout: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self.heading = ""
        self.description = ""
        self.chunks: list[str] = []
        self._skipped = _ALWAYS_SKIPPED | _LAYOUT if skip_layout else _ALWAYS_SKIPPED
        self._stack: list[str] = []  # the ignored elements we are inside of
        self._in: str | None = None  # "title" or "h1" while inside one
        self._h1: list[str] = []
        self._title: list[str] = []
        self._title_len = 0

    @property
    def title(self) -> str:
        """The page title, cut to :data:`MAX_TITLE` characters."""
        return " ".join("".join(self._title).split())[:MAX_TITLE]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            meta = {k.lower(): v or "" for k, v in attrs}
            if meta.get("property", meta.get("name", "")).lower() in {"og:title", "twitter:title"}:
                self.heading = self.heading or meta.get("content", "")
            if (
                meta.get("name", "").lower() in {"description", "og:description"}
                or meta.get("property") == "og:description"
            ):
                self.description = self.description or meta.get("content", "")
            return
        if tag in self._skipped:
            if len(self._stack) < MAX_SKIP_DEPTH:
                self._stack.append(tag)
        elif tag in {"title", "h1"} and not self._stack:
            self._in = tag
        if tag in _BLOCKS:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._stack:  # a stray end tag is ignored; an unclosed element is closed with its parent's end tag
            del self._stack[len(self._stack) - 1 - self._stack[::-1].index(tag) :]
        elif tag == "h1" and self._in == "h1":
            self.heading = self.heading or " ".join("".join(self._h1).split())
            self._h1, self._in = [], None
        elif tag == self._in:
            self._in = None
        elif tag in {"body", "html"}:
            self._stack.clear()
        if tag in _BLOCKS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._stack:
            return
        if self._in == "title":
            self._title.append(data)
            self._title_len += len(data)
            if self._title_len > MAX_TITLE:  # an unclosed <title> would swallow the page
                self._in = None
            return
        if self._in == "h1":
            self._h1.append(data)
        self.chunks.append(data)


def html_text(markup: str, *, limit: int) -> tuple[str, str]:
    """The title and the visible text of an HTML page.

    Args:
        markup: The page's HTML.
        limit: Cut the text to this many characters.

    Returns:
        ``(title, text)``: the page title (the social-media title or first heading when there is no ``<title>``) and the
        text, one paragraph per line, whitespace collapsed. When the page has almost no text (rendered by JavaScript),
        its description is appended.
    """
    markup = markup[:MAX_MARKUP]
    title, text, description = _read(markup, skip_layout=True)
    if not text:  # the menus may be all there is (an unclosed <aside> swallowed the page)
        title2, text2, description2 = _read(markup, skip_layout=False)
        if len(text2) > len(text):
            title, text, description = title or title2, text2, description or description2
    if len(text) < MIN_TEXT and description:  # a page built by JavaScript still says what it is about
        text = f"{text}\n{description}".strip()
    return title, text[:limit]


def _read(markup: str, *, skip_layout: bool) -> tuple[str, str, str]:
    """One parse of ``markup``: ``(title, text, description)``."""
    reader = _Reader(skip_layout=skip_layout)
    try:
        reader.feed(markup)
        reader.close()
    except (AssertionError, ValueError):  # html.parser can choke on truncated or hostile markup: keep what it saw
        logger.debug("html parser stopped early", exc_info=True)
    lines = (" ".join(line.split()) for line in "".join(reader.chunks).splitlines())
    title = " ".join((reader.title or reader.heading).split())[:MAX_TITLE]
    return title, "\n".join(line for line in lines if line), " ".join(reader.description.split())


def decode(page: Page) -> str:
    """The text of a downloaded page: the declared charset, else the one named in the markup, else UTF-8."""
    declared = page.charset
    if not declared:
        found = _CHARSET.search(page.body[:2048])
        declared = found.group(1).decode("ascii", "replace") if found else "utf-8"
    try:
        return page.body.decode(declared, errors="replace")
    except (LookupError, UnicodeError):  # an unknown charset name, or a codec that cannot decode text
        return page.body.decode("utf-8", errors="replace")
