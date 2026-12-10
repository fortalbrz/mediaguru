"""Tests for ``mediaguru.pipelines.web`` (mock HTTP transport, no network)."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from mediaguru.errors import ConfigError
from mediaguru.pipelines import arxiv, publishing, web
from mediaguru.pipelines.web import Page, decode, drive_download_url, fetch, fetch_page, html_text, pdf_text
from tests.pipelines.test_arxiv import minimal_pdf

URL = "https://example.com/doc"


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the retry back-off sleep and record the delays."""
    delays: list[float] = []

    async def no_sleep(seconds: float) -> None:  # ruff: ignore[unused-async]
        delays.append(seconds)

    monkeypatch.setattr(web.asyncio, "sleep", no_sleep)
    return delays


# -- drive_download_url ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "link",
    [
        "https://drive.google.com/file/d/1AbCdEfGhIjKlMn/view?usp=sharing",
        "https://drive.google.com/file/d/1AbCdEfGhIjKlMn",
        "https://drive.google.com/open?id=1AbCdEfGhIjKlMn",
        "https://drive.google.com/open?usp=sharing&id=1AbCdEfGhIjKlMn",
        "https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMn",
    ],
)
def test_drive_download_url_rewrites_the_known_shapes(link: str) -> None:
    assert drive_download_url(link) == "https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMn"


@pytest.mark.parametrize(
    "link",
    [
        "https://example.com/file/d/1AbCdEfGhIjKlMn/view",
        "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMn",
        "https://drive.google.com/file/d/short/view",  # an id has at least 10 characters
        "https://drive.google.com/open?id=",
        "",
    ],
)
def test_drive_download_url_ignores_everything_else(link: str) -> None:
    assert drive_download_url(link) is None


# -- fetch_page / fetch ---------------------------------------------------------------------------------------


async def test_fetch_page_returns_body_content_type_and_charset() -> None:
    http = client(
        lambda _r: httpx.Response(200, content=b"hi", headers={"Content-Type": "Text/HTML; Charset=ISO-8859-1"})
    )
    page = await fetch_page(http, URL, cap=100)
    assert page == Page(b"hi", "text/html", "iso-8859-1")


async def test_fetch_page_without_content_type_has_empty_fields() -> None:
    page = await fetch_page(client(lambda _r: httpx.Response(200, content=b"hi")), URL, cap=100)
    assert page == Page(b"hi", "", "")


async def test_fetch_page_sends_the_query_parameters() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, content=b"ok")

    await fetch_page(client(handler), URL, cap=100, params={"url": "https://x.com/a/status/1", "dnt": "true"})
    assert seen[0].params["url"] == "https://x.com/a/status/1"
    assert seen[0].params["dnt"] == "true"
    assert seen[0].path == "/doc"


async def test_fetch_returns_just_the_body() -> None:
    assert await fetch(client(lambda _r: httpx.Response(200, content=b"body")), URL, cap=100) == b"body"


async def test_a_client_error_is_final_and_not_retried(sleeps: list[float]) -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404)

    with pytest.raises(ConfigError, match=r"example\.com answered HTTP 404"):
        await fetch_page(client(handler), URL, cap=100, retries=3)
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [403, 410, 400])
async def test_every_4xx_raises(status: int) -> None:
    with pytest.raises(ConfigError, match=f"HTTP {status}"):
        await fetch_page(client(lambda _r: httpx.Response(status)), URL, cap=100, retries=0)


async def test_retries_429_5xx_and_network_errors_with_backoff(sleeps: list[float]) -> None:
    answers: list[Any] = [httpx.Response(503), httpx.ConnectError("down"), httpx.Response(429), httpx.Response(200)]

    def handler(_r: httpx.Request) -> httpx.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    page = await fetch_page(client(handler), URL, cap=100, retries=3)
    assert page.body == b""
    assert sleeps == [1.0, 2.0, 4.0]
    assert answers == []


async def test_backoff_is_capped_at_eight_seconds(sleeps: list[float]) -> None:
    with pytest.raises(ConfigError):
        await fetch_page(client(lambda _r: httpx.Response(500)), URL, cap=100, retries=6)
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]  # no sleep after the last attempt


async def test_gives_up_after_the_retries_naming_the_status(sleeps: list[float]) -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(502)

    with pytest.raises(ConfigError, match=r"example\.com failed: HTTP 429/5xx"):
        await fetch_page(client(handler), URL, cap=100, retries=2)
    assert len(calls) == 3  # 1 try + 2 retries


async def test_gives_up_after_network_errors_naming_the_exception(sleeps: list[float]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ConfigError, match="failed: ReadTimeout"):
        await fetch_page(client(handler), URL, cap=100, retries=1)
    assert sleeps == [1.0]


async def test_zero_retries_means_one_attempt_and_no_sleep(sleeps: list[float]) -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(ConfigError):
        await fetch_page(client(handler), URL, cap=100, retries=0)
    assert len(calls) == 1
    assert sleeps == []


async def test_content_length_over_the_cap_is_refused_before_reading() -> None:
    with pytest.raises(ConfigError, match=r"too large \(200 bytes, limit 100\)"):
        await fetch_page(client(lambda _r: httpx.Response(200, content=b"x" * 200)), URL, cap=100)


async def test_a_body_exactly_at_the_cap_is_accepted() -> None:
    page = await fetch_page(client(lambda _r: httpx.Response(200, content=b"x" * 100)), URL, cap=100)
    assert len(page.body) == 100


async def test_a_streamed_body_over_the_cap_is_aborted_without_retry(sleeps: list[float]) -> None:
    calls: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:  # ruff: ignore[unused-async]
        for _ in range(5):
            yield b"x" * 60

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=chunks())  # no Content-Length: chunked

    with pytest.raises(ConfigError, match="larger than 100 bytes"):
        await fetch_page(client(handler), URL, cap=100, retries=3)
    assert len(calls) == 1  # too big is final, not transient
    assert sleeps == []


async def test_a_lying_content_length_does_not_bypass_the_cap() -> None:
    """A tiny declared length with a big streamed body must still hit the streaming check."""

    async def chunks() -> AsyncIterator[bytes]:  # ruff: ignore[unused-async]
        for _ in range(5):
            yield b"x" * 60

    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": "abc"}, content=chunks())

    with pytest.raises(ConfigError, match="larger than 100 bytes"):
        await fetch_page(client(handler), URL, cap=100)


def test_the_moved_helpers_still_come_from_arxiv() -> None:
    assert arxiv.ensure_link is publishing.ensure_link
    assert arxiv.fetch is web.fetch
    assert arxiv.pdf_text is web.pdf_text
    assert arxiv.DRIVE_ID is web.DRIVE_ID


# -- pdf_text -------------------------------------------------------------------------------------------------


def test_pdf_text_reads_bytes() -> None:
    assert pdf_text(minimal_pdf("Hello   quant   world"), limit=1000) == "Hello quant world"


def test_pdf_text_reads_a_path(tmp_path: Path) -> None:
    path = tmp_path / "a.pdf"
    path.write_bytes(minimal_pdf("From a file"))
    assert pdf_text(path, limit=1000) == "From a file"


def test_pdf_text_is_cut_to_the_limit() -> None:
    assert pdf_text(minimal_pdf("abcdefghij"), limit=4) == "abcd"


def test_pdf_text_stops_reading_pages_once_the_limit_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf  # noqa: PLC0415

    read: list[int] = []

    class FakePage:
        def __init__(self, n: int, text: str | None) -> None:
            self.n, self.text = n, text

        def extract_text(self) -> str | None:
            read.append(self.n)
            return self.text

    class FakeReader:
        def __init__(self, _source: object) -> None:
            self.pages = [FakePage(0, None), FakePage(1, "aaaa  bbbb"), FakePage(2, "cccc"), FakePage(3, "dddd")]

    monkeypatch.setattr(pypdf, "PdfReader", FakeReader)
    assert pdf_text(b"%PDF", limit=9).split() == ["aaaa", "bbb"]  # cut to 9 characters (the empty page leaves a gap)
    assert read == [0, 1]  # page 1 reached the limit (an empty page counts for nothing); 2 and 3 never read


def test_pdf_text_of_a_pdf_without_text_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf  # noqa: PLC0415

    class Blank:
        def extract_text(self) -> str | None:
            return None

    class FakeReader:
        def __init__(self, _source: object) -> None:
            self.pages = [Blank()]

    monkeypatch.setattr(pypdf, "PdfReader", FakeReader)
    assert not pdf_text(b"%PDF", limit=100)


def test_pdf_text_without_pypdf_explains_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(ConfigError, match="pypdf"):
        pdf_text(b"%PDF-1.4", limit=10)


@pytest.mark.parametrize("junk", [b"%PDF-1.4 this is not a pdf", b"", b"%PDF-1.4\n%%EOF"])
def test_pdf_text_of_a_corrupt_pdf_is_a_config_error(junk: bytes) -> None:
    with pytest.raises(ConfigError, match="cannot read the PDF"):
        pdf_text(junk, limit=100)


def test_pdf_text_of_a_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read the PDF"):
        pdf_text(tmp_path / "nope.pdf", limit=100)


def test_pdf_text_turns_a_value_error_into_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf  # noqa: PLC0415

    class Broken:
        def __init__(self, _source: object) -> None:
            raise ValueError("bad xref")

    monkeypatch.setattr(pypdf, "PdfReader", Broken)
    with pytest.raises(ConfigError, match="bad xref"):
        pdf_text(b"%PDF", limit=100)


# -- html_text ------------------------------------------------------------------------------------------------


def test_html_text_returns_title_and_paragraph_per_line() -> None:
    title, text = html_text(
        "<html><head><title>  My \n Page </title></head><body><p>First   para</p><p>Second<br>line</p></body></html>",
        limit=1000,
    )
    assert title == "My Page"
    assert text == "First para\nSecond\nline"


def test_html_text_skips_scripts_styles_and_menus_but_reads_forms() -> None:
    markup = (
        "<html><head><style>body{color:red}</style><script>var x = 'SCRIPT';</script></head><body>"
        "<nav>NAVMENU</nav><header>HEADER kept</header><aside>ASIDE</aside><form><label>FORM</label></form>"
        "<noscript>NOSCRIPT</noscript><template>TEMPLATE</template><svg>SVGTEXT</svg><iframe>IFRAME</iframe>"
        "<p>Real content</p><footer>FOOTER</footer></body></html>"
    )
    _, text = html_text(markup, limit=1000)
    assert text == "HEADER keptFORM\nReal content"  # many sites wrap the whole page in a <form>


def test_html_text_nested_skipped_tags_stay_hidden_until_the_outer_one_closes() -> None:
    _, text = html_text("<nav><nav>inner</nav>still hidden</nav><p>shown</p>", limit=1000)
    assert text == "shown"


def test_html_text_a_stray_closing_tag_does_not_hide_the_page() -> None:
    _, text = html_text("</nav></script><p>visible</p>", limit=1000)
    assert text == "visible"


def test_html_text_an_unclosed_script_hides_only_itself() -> None:
    _, text = html_text("<p>visible</p><script>alert(1)", limit=1000)
    assert text == "visible"


def test_html_text_decodes_entities() -> None:
    _, text = html_text("<p>Fish &amp; chips &#169; 2026 &lt;b&gt; caf&eacute;</p>", limit=1000)
    assert text == "Fish & chips \N{COPYRIGHT SIGN} 2026 <b> caf\N{LATIN SMALL LETTER E WITH ACUTE}"


def test_html_text_title_wins_over_headings_and_social_titles() -> None:
    markup = '<head><title>Real</title><meta property="og:title" content="Social"></head><h1>Heading</h1>'
    assert html_text(markup, limit=100)[0] == "Real"


def test_html_text_falls_back_to_the_social_title_then_the_first_heading() -> None:
    og = '<head><meta property="og:title" content="Social title"></head><body><h1>Heading</h1></body>'
    assert html_text(og, limit=100)[0] == "Social title"
    tw = '<head><meta name="twitter:title" content="Tweet title"></head>'
    assert html_text(tw, limit=100)[0] == "Tweet title"
    assert html_text("<body><h1> The  heading </h1><h1>Second</h1></body>", limit=100)[0] == "The heading"


def test_html_text_a_heading_before_the_social_title_is_kept() -> None:
    assert html_text('<h1>Heading</h1><meta property="og:title" content="Late">', limit=100)[0] == "Heading"


def test_html_text_has_no_title_when_there_is_nothing_to_use() -> None:
    assert html_text("<p>just text</p>", limit=100) == ("", "just text")


def test_html_text_ignores_meta_tags_that_are_not_titles() -> None:
    markup = (
        '<meta name="viewport" content="width=device-width"><meta charset="utf-8"><meta property="og:title"><p>x</p>'
    )
    assert html_text(markup, limit=100) == ("", "x")


def test_html_text_a_menu_heading_does_not_become_the_title() -> None:
    title, _ = html_text("<nav><h1>Site menu</h1></nav><h1>Article</h1>", limit=100)
    assert title == "Article"


def test_html_text_title_text_is_not_part_of_the_body_text() -> None:
    assert html_text("<title>T</title><p>body</p>", limit=100) == ("T", "body")


def test_html_text_is_cut_to_the_limit() -> None:
    _, text = html_text("<p>" + "word " * 100 + "</p>", limit=20)
    assert len(text) == 20


def test_html_text_survives_truncated_and_hostile_markup() -> None:
    for markup in ("<<<>>>", "<!-- never closed <p>x", "<a href='", "<p>ok</p><div", "<![CDATA[ x", "<p\x00>nul", ""):
        title, text = html_text(markup, limit=100)
        assert isinstance(title, str)
        assert isinstance(text, str)


@pytest.mark.parametrize("error", [AssertionError("parser"), ValueError("parser")])
def test_html_text_keeps_what_the_parser_saw_when_it_chokes(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def broken_close(_self: object) -> None:
        raise error

    monkeypatch.setattr(web._Reader, "close", broken_close)
    assert html_text("<title>T</title><p>kept</p>", limit=100) == ("T", "kept")


def test_html_text_an_svg_title_does_not_pollute_the_page_title() -> None:
    markup = "<head><title>My Page</title></head><body><svg><title>Logo</title></svg><p>text</p></body>"
    assert html_text(markup, limit=100) == ("My Page", "text")


def test_html_text_a_page_wrapped_in_a_form_is_read() -> None:
    markup = "<html><head><title>T</title></head><body><form><div><h1>Report</h1><p>Real article text.</p></div></form>"
    assert html_text(markup, limit=1000) == ("T", "Report\nReal article text.")


def test_html_text_an_unclosed_aside_does_not_hide_everything() -> None:
    title, text = html_text("<body><aside><p>All the words are here.</p></body>", limit=1000)
    assert text == "All the words are here."
    assert not title


def test_html_text_menus_are_kept_only_when_nothing_else_is_there() -> None:
    assert html_text("<nav>Home</nav><p>Body</p>", limit=100)[1] == "Body"
    assert html_text("<nav>Home</nav>", limit=100)[1] == "Home"


def test_decode_survives_a_codec_that_cannot_decode_text() -> None:
    assert decode(Page(b"<meta charset=undefined>hello", "text/html", "")).endswith("hello")


def test_html_text_a_heading_with_inline_markup_is_whole() -> None:
    assert html_text("<h1>Big <em>news</em> today</h1>", limit=100)[0] == "Big news today"


# -- decode ---------------------------------------------------------------------------------------------------


def test_decode_uses_the_declared_charset() -> None:
    assert decode(Page("café".encode("latin-1"), "text/html", "iso-8859-1")) == "café"


def test_decode_declared_charset_beats_the_markup() -> None:
    body = b'<meta charset="utf-8">caf\xe9'
    assert decode(Page(body, "text/html", "latin-1")).endswith("café")


def test_decode_reads_the_charset_from_a_meta_tag() -> None:
    body = b'<html><head><meta charset="windows-1252"></head>caf\xe9 \x93q\x94'
    assert decode(Page(body)).endswith("café “q”")


def test_decode_reads_the_charset_from_an_http_equiv_meta_tag() -> None:
    body = b'<meta http-equiv="Content-Type" content="text/html; charset=ISO-8859-1">caf\xe9'
    assert decode(Page(body)).endswith("café")


def test_decode_ignores_a_meta_charset_far_into_the_body() -> None:
    body = b"x" * 3000 + b'<meta charset="latin-1">caf\xe9'
    assert decode(Page(body)).endswith("caf�")  # still UTF-8: the invalid byte is replaced, not mis-decoded


def test_decode_defaults_to_utf8_and_replaces_bad_bytes() -> None:
    assert decode(Page("café".encode())) == "café"
    assert decode(Page(b"ok \xff\xfe end")) == "ok �� end"


@pytest.mark.parametrize("declared", ["x-no-such-charset", "bogus"])
def test_decode_an_unknown_declared_charset_falls_back_to_utf8(declared: str) -> None:
    assert decode(Page("café".encode(), "text/html", declared)) == "café"


def test_decode_an_unknown_meta_charset_falls_back_to_utf8() -> None:
    assert decode(Page(b'<meta charset="bogus">caf\xc3\xa9')).endswith("café")
