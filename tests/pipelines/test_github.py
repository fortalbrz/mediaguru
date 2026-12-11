"""Tests for ``mediaguru.pipelines.github`` (mock HTTP transport, scripted fake chats, stub client; no network)."""

from __future__ import annotations

import base64
import json
import random
from pathlib import Path
from typing import Any

import httpx
import pytest

from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.github import GithubBlacklist, GithubPost, Repo, parse_repo, parse_target, subjects_of
from tests.pipelines.test_arxiv import FakeChat, Router, StubMG, settings

README = (
    "# Fastlib\n\n![badge](https://img.shields.io/x.svg)\n\nFastlib prices options **very fast** with vectorised numpy code. "  # noqa: E501
    * 3
)
LINK = "https://github.com/acme/fastlib"
TAGS = "#quant #python #options"


def repo_json(owner: str = "acme", name: str = "fastlib", stars: int = 900) -> dict[str, Any]:
    return {
        "owner": {"login": owner},
        "name": name,
        "description": "Fast option pricing",
        "stargazers_count": stars,
        "language": "Python",
        "topics": ["quant", "options"],
    }


class Api:
    """A mock GitHub API: records requests; ``search`` is the list of repositories the search returns."""

    def __init__(self, search: list[dict[str, Any]] | None = None, *, readme: str | None = README) -> None:
        self.search = search if search is not None else [repo_json()]
        self.readme = readme
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/search/repositories":
            return httpx.Response(200, json={"items": self.search})
        if path.endswith("/readme"):
            if self.readme is None:
                return httpx.Response(404, json={})
            return httpx.Response(
                200, json={"encoding": "base64", "content": base64.b64encode(self.readme.encode()).decode()}
            )
        owner, name = path.split("/")[2:4]
        if owner == "ghost":
            return httpx.Response(404, json={})
        return httpx.Response(200, json=repo_json(owner, name))

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def posts(tags: str = TAGS) -> str:
    return f"===LINKEDIN===\nFastlib prices options fast. {LINK} {tags}\n===X===\nFast option pricing. {LINK} {tags}\n"


def make(tmp_path: Path, api: Api, *chats: FakeChat, **kw: Any) -> tuple[GithubPost, StubMG]:
    mg = StubMG(settings(tmp_path, **kw))
    return GithubPost(mg, chat_factory=Router(*chats), http=api.client(), rng=random.Random(1)), mg  # noqa: S311  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "uri",
    [
        LINK,
        f"{LINK}/",
        f"{LINK}.git",
        f"{LINK}/tree/main/src",
        "github.com/acme/fastlib",
        "acme/fastlib",
        f"  {LINK}?tab=x",
    ],
)
def test_parse_repo_accepts_repository_addresses(uri: str) -> None:
    assert parse_repo(uri) == ("acme", "fastlib")


@pytest.mark.parametrize("uri", ["", "https://example.com/acme/fastlib", "acme", "https://github.com/acme", "a/b/c"])
def test_parse_repo_rejects_the_rest(uri: str) -> None:
    with pytest.raises(ValidationError):
        parse_repo(uri)


def test_parse_target_and_subjects() -> None:
    assert parse_target("trend quant; ai") == (True, "quant; ai")
    assert parse_target("TREND") == (True, "")
    assert parse_target(LINK) == (False, LINK)
    assert subjects_of(" a ;; b ;") == ["a", "b"]


async def test_resume_of_a_repository_reads_the_readme_and_posts_with_the_link(tmp_path: Path) -> None:
    api = Api()
    svc, mg = make(tmp_path, api, FakeChat("A fast option pricing library."), FakeChat(posts()))
    run = await svc.arun(LINK)
    assert run.published
    assert run.repo.full_name == "acme/fastlib"
    assert "badge" not in run.document.text  # images are gone
    assert "very fast" in run.document.text
    assert len(mg.sent) == 2
    assert all(LINK in text for _, text, _ in mg.sent)
    assert "acme/fastlib" in GithubBlacklist(tmp_path / "github_blacklist.json").keys()  # noqa: SIM118


async def test_dry_run_sends_and_blacklists_nothing(tmp_path: Path) -> None:
    svc, mg = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts()))
    run = await svc.arun(LINK, dry_run=True)
    assert not run.published
    assert mg.sent == []
    assert not (tmp_path / "github_blacklist.json").exists()


async def test_declined_confirmation_sends_nothing(tmp_path: Path) -> None:
    svc, mg = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts()))
    run = await svc.arun(LINK, confirm=lambda _r: False)
    assert not run.published
    assert mg.sent == []


async def test_missing_repository_is_a_validation_error(tmp_path: Path) -> None:
    svc, _ = make(tmp_path, Api())
    with pytest.raises(ValidationError, match="no ghost/x"):
        await svc.arun("ghost/x")


async def test_repository_without_readme_falls_back_to_its_facts(tmp_path: Path) -> None:
    svc, _ = make(tmp_path, Api(readme=None), FakeChat("s"), FakeChat(posts()))
    run = await svc.arun(LINK)
    assert run.published
    assert "Fast option pricing" in run.document.text


def test_document_without_enough_text_is_refused() -> None:
    with pytest.raises(ValidationError, match="no README"):
        GithubPost.document(Repo("a", "b"), {})


async def test_wrong_number_of_hashtags_is_retried_once_then_refused(tmp_path: Path) -> None:
    svc, mg = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts("#one")), FakeChat(posts(TAGS)))
    run = await svc.arun(LINK)
    assert run.published
    assert len(mg.sent) == 2
    svc2, mg2 = make(tmp_path / "b", Api(), FakeChat("s"), FakeChat(posts("#one")), FakeChat(posts("#a #b #c #d #e")))
    with pytest.raises(ValidationError, match="2 to 4 hashtags"):
        await svc2.arun(LINK)
    assert mg2.sent == []


async def test_trend_picks_the_first_repository_that_is_not_blacklisted_and_blacklists_it(tmp_path: Path) -> None:
    api = Api([repo_json("old", "posted"), repo_json("acme", "fastlib")])
    GithubBlacklist(tmp_path / "github_blacklist.json").add(Repo("Old", "Posted"))  # case-insensitive
    svc, mg = make(tmp_path, api, FakeChat("s"), FakeChat(posts()))
    run = await svc.arun("quant finance; options", trend=True)
    assert run.repo.full_name == "acme/fastlib"
    assert run.subject in {"quant finance", "options"}
    query = next(r for r in api.requests if r.url.path == "/search/repositories").url.params
    assert query["sort"] == "stars"
    assert "created:>" in query["q"]
    assert run.subject in query["q"]
    assert run.published
    assert GithubBlacklist(tmp_path / "github_blacklist.json").keys() == {"old/posted", "acme/fastlib"}
    assert len(mg.sent) == 2


async def test_trend_with_everything_blacklisted_fails_before_any_post(tmp_path: Path) -> None:
    GithubBlacklist(tmp_path / "github_blacklist.json").add(Repo("acme", "fastlib"))
    svc, mg = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts()))
    with pytest.raises(ValidationError, match="blacklist"):
        await svc.arun("quant", trend=True)
    assert mg.sent == []


async def test_trend_without_subjects_uses_common_topics_or_explains(tmp_path: Path) -> None:
    svc, _ = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts()), common_topics=("risk",))
    run = await svc.arun("", trend=True)
    assert run.subject == "risk"
    svc2, _ = make(tmp_path / "c", Api())
    with pytest.raises(ConfigError, match="no subject"):
        await svc2.arun("", trend=True)


async def test_an_explicit_link_is_not_vetoed_by_the_blacklist(tmp_path: Path) -> None:
    GithubBlacklist(tmp_path / "github_blacklist.json").add(Repo("acme", "fastlib"))
    svc, mg = make(tmp_path, Api(), FakeChat("s"), FakeChat(posts()))
    assert (await svc.arun(LINK)).published
    assert len(mg.sent) == 2


async def test_unreadable_blacklist_stops_trend_but_not_a_published_post_report(tmp_path: Path) -> None:
    path = tmp_path / "github_blacklist.json"
    path.write_text("not json", encoding="utf-8")
    svc, _ = make(tmp_path, Api())
    with pytest.raises(ConfigError, match="unreadable"):
        await svc.arun("quant", trend=True)


async def test_rate_limit_is_explained(tmp_path: Path) -> None:
    mg = StubMG(settings(tmp_path))
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(403, json={})))
    svc = GithubPost(mg, chat_factory=Router(), http=http)  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        await svc.arun(LINK)


def test_blacklist_file_format(tmp_path: Path) -> None:
    bl = GithubBlacklist(tmp_path / "b.json")
    bl.add(Repo("Acme", "FastLib"))
    bl.add(Repo("acme", "fastlib"))  # idempotent
    data = json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in data["repos"]] == ["acme/fastlib"]
