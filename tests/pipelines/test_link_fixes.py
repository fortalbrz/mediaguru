"""Regression tests for the link handling of ``/resume``: what a model does to a link, and what a link can be."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mediaguru.drafting import Draft, place_links, trim_url
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.link_resume import check_link, read_page
from mediaguru.pipelines.publishing import ensure_link, strip_links
from mediaguru.pipelines.web import Page, decode
from tests.pipelines.test_arxiv import FakeChat, settings
from tests.pipelines.test_link_resume import BODY, LINK, X_LINK, Site, doc_of, make, posts_reply

WIKI = "https://en.wikipedia.org/wiki/Sharpe_(ratio)"


# -- trim_url / place_links -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("https://e.com/a.", "https://e.com/a"),
        ("https://e.com/a**", "https://e.com/a"),
        ("https://e.com/a)", "https://e.com/a"),
        ("https://e.com/a),", "https://e.com/a"),
        (WIKI, WIKI),
        (WIKI + ".", WIKI),
        (WIKI + ")", WIKI),
        ("https://e.com/a”", "https://e.com/a"),
        ("https://e.com/a…", "https://e.com/a"),
        ("https://e.com/a?b=1&c=2", "https://e.com/a?b=1&c=2"),
    ],
)
def test_trim_url(raw: str, kept: str) -> None:
    assert trim_url(raw) == kept


@pytest.mark.parametrize(
    "text",
    [f"Read {WIKI}.", f"**{LINK}** is good", f"“{LINK}” is good", f"is good ({LINK})", f"is good {LINK}*"],
)
def test_place_links_keeps_a_decorated_link_whole_and_leaves_no_debris(text: str) -> None:
    out = place_links(text)
    assert out.endswith((LINK, WIKI))
    assert "**" not in out
    assert "“" not in out
    assert "()" not in out


# -- strip_links / ensure_link ----------------------------------------------------------------------------------


def test_strip_links_removes_only_whole_links() -> None:
    text = f"short {LINK}?s=1 and {LINK}, done"
    assert strip_links(text, {LINK}) == f"short {LINK}?s=1 and, done"
    assert strip_links(text, set()) == text


def draft_of(text: str, platform: str = "linkedin", parts: tuple[str, ...] = ()) -> Draft:
    return Draft(platform, None, text, len(text), 3000 if platform == "linkedin" else 280, parts=parts)


def test_ensure_link_removes_a_duplicate_link(tmp_path: Path) -> None:
    out = ensure_link(draft_of(f"{LINK}\nbody {LINK}\n#tag"), LINK, settings=settings(tmp_path))
    assert out.text.count(LINK) == 1
    assert out.text.endswith("#tag")


def test_ensure_link_drops_the_shortened_copy_of_the_link(tmp_path: Path) -> None:
    short = X_LINK.split("?")[0]
    out = ensure_link(draft_of(f"look {short} here"), X_LINK, settings=settings(tmp_path), drop={short})
    assert out.text == f"look here\n\n{X_LINK}"


def test_ensure_link_moves_a_thread_link_to_the_last_tweet(tmp_path: Path) -> None:
    parts = (f"first {LINK}", f"second {LINK}", "third #q")
    d = draft_of("\n---\n".join(parts), "x", parts)
    out = ensure_link(d, LINK, settings=settings(tmp_path))
    assert out.parts[0] == "first"
    assert out.parts[1] == "second"
    assert out.parts[2] == f"third\n\n{LINK}\n\n#q"
    assert sum(p.count(LINK) for p in out.parts) == 1


def test_ensure_link_leaves_a_correct_thread_alone(tmp_path: Path) -> None:
    parts = ("first", f"last\n\n{LINK}\n\n#q")
    d = draft_of("\n---\n".join(parts), "x", parts)
    assert ensure_link(d, LINK, settings=settings(tmp_path)) is d


# -- LinkResumePost.draft ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("decoration", ["**{}**", "“{}”", "({})", "{}*", "{}…"])
async def test_draft_accepts_the_link_however_the_model_decorates_it(tmp_path: Path, decoration: str) -> None:
    link = decoration.format(LINK)
    svc, _ = make(tmp_path, FakeChat(posts_reply(f"Read {link} now", f"Read {link} now")))
    drafts = await svc.draft(doc_of(), "s")
    assert [d.text.count(LINK) for d in drafts] == [1, 1]
    assert all(d.text.endswith(LINK) for d in drafts)


async def test_draft_repairs_a_link_the_model_shortened(tmp_path: Path) -> None:
    short = X_LINK.split("?")[0]
    svc, _ = make(tmp_path, FakeChat(posts_reply(f"Look {short}", f"Look {short}")))
    drafts = await svc.draft(doc_of(link=X_LINK), "s")
    assert all(d.text.count("https://") == 1 and X_LINK in d.text for d in drafts)


async def test_draft_still_rejects_a_link_that_is_not_the_original(tmp_path: Path) -> None:
    svc, _ = make(tmp_path, FakeChat(posts_reply("see https://evil.example/x", "see https://evil.example/x")))
    with pytest.raises(ValidationError, match=r"evil\.example"):
        await svc.draft(doc_of(), "s")


# -- bad links --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("link", ["http://[abc", "https://example.com:80a/", "https://example.com/\x00x"])
def test_check_link_turns_a_malformed_address_into_a_validation_error(link: str) -> None:
    with pytest.raises(ValidationError, match="not a valid link"):
        check_link(link)


async def test_a_malformed_address_never_reaches_the_network(tmp_path: Path) -> None:
    site = Site()
    svc, _ = make(tmp_path, site=site)
    with pytest.raises(ValidationError):
        await svc.read("http://[abc")
    assert site.requests == []


# -- what comes back --------------------------------------------------------------------------------------------


def test_read_page_binary_data_without_a_content_type_is_not_text() -> None:
    with pytest.raises(ValidationError, match="not text"):
        read_page(LINK, Page(bytes(range(256)) * 5, ""))


def test_read_page_a_drive_virus_scan_warning_is_not_the_document() -> None:
    warning = f"<html><body><p>Google Drive can't scan this file for viruses. {BODY}</p></body></html>"
    with pytest.raises(ValidationError, match="Google Drive would not hand"):
        read_page(LINK, Page(warning.encode(), "text/html"))


def test_decode_survives_a_hostile_charset_name() -> None:
    assert decode(Page(b"hello", "text/html", "undefined")) == "hello"


async def test_an_invalid_url_inside_the_http_layer_is_a_config_error() -> None:
    from mediaguru.pipelines.web import fetch_page

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http:
        with pytest.raises(ConfigError, match="not a usable address"):
            await fetch_page(http, "https://example.com:80a/", cap=10)
