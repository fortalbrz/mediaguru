"""``GithubPost``: summarize a GitHub repository from its README and publish it with the repository link.

Started from ``mediaguru chat`` with ``/github URI`` or ``/github trend [SUBJECT[;SUBJECT...]]`` (also a ``scheduler``
entry). The pipeline:

1. **find** the repository: the one at ``URI`` (``https://github.com/owner/name`` or ``owner/name``), or, with
   ``trend``, the most starred recently created repository about one of the subjects (chosen at random;
   ``[llm] common_topics`` when none is given) that is not in the blacklist (``<data_dir>/github_blacklist.json``);
2. **read** its description, facts and README (GitHub REST API; ``GITHUB_TOKEN`` in the environment raises the rate
   limit, it is optional);
3. **summarize** it and **draft** one post per platform and language, ending with the repository link followed by 2 to 4
   hashtags (:data:`MIN_TAGS` .. :data:`MAX_TAGS`);
4. **publish** (after a confirmation in the chat) and blacklist the repository once a platform accepted a post.

An explicit ``URI`` is never vetoed by the blacklist (you asked for it), but it is added to it, so ``trend`` does not
pick it later.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from mediaguru.client import MediaGuru
from mediaguru.drafting import ChatLike, Draft, default_chat
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.models import PostResult
from mediaguru.pipelines.link_resume import MAX_SOURCE_CHARS, MIN_TEXT_CHARS, Document, LinkResumePost, _clean
from mediaguru.pipelines.publishing import PostImage, publish_drafts, try_make_image
from mediaguru.pipelines.web import USER_AGENT, decode, fetch_page, refuse_private

logger = logging.getLogger(__name__)

API = "https://api.github.com"
BLACKLIST_FILE = "github_blacklist.json"
MIN_TAGS, MAX_TAGS = 2, 4
WINDOWS = (30, 90, 365)  # days back a "trending" repository may have been created, tried in turn
PER_PAGE = 30
MAX_API_BYTES = 5_000_000
_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?=[/?#]|$)", re.IGNORECASE)
_SHORT = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_TAG = re.compile(r"<[^>]+>")
_HASHTAG = re.compile(r"(?<!\w)#\w+")

HASHTAG_RULES = (
    "This is a GitHub repository. Say what it does, who it is for and what stands out. Each post MUST end with the "
    f"repository link and then {MIN_TAGS} to {MAX_TAGS} relevant hashtags (no more, no fewer)."
)


@dataclass(frozen=True, slots=True)
class Repo:
    """A GitHub repository.

    Attributes:
        owner: Account or organization.
        name: Repository name.
        description: Its one-line description ("" when it has none).
        stars: Star count.
        language: Main language ("" when unknown).
        topics: Its GitHub topics.
    """

    owner: str
    name: str
    description: str = ""
    stars: int = 0
    language: str = ""
    topics: tuple[str, ...] = ()

    @property
    def full_name(self) -> str:
        """``owner/name``."""
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        """Blacklist key (GitHub names are case-insensitive)."""
        return self.full_name.lower()

    @property
    def link(self) -> str:
        """The canonical address, the one the posts carry."""
        return f"https://github.com/{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class GithubRun:
    """What one run produced.

    Attributes:
        repo: The repository.
        document: What was read (``document.link`` is the repository link).
        summary: The summary written from it.
        drafts: The posts.
        published: True when at least one platform accepted a post (the repository is then blacklisted).
        results: Per draft, what each platform answered (empty until published).
        subject: The subject the repository was found for (None for an explicit URI).
        warning: A problem after publishing (the blacklist could not be saved); the posts did go out.
    """

    repo: Repo
    document: Document
    summary: str
    drafts: list[Draft]
    published: bool = False
    results: list[tuple[Draft, list[PostResult]]] = field(default_factory=list)
    subject: str | None = None
    warning: str | None = None


def parse_repo(uri: str) -> tuple[str, str]:
    """Owner and name of a repository address.

    Args:
        uri: ``https://github.com/owner/name`` (anything may follow), ``github.com/owner/name`` or ``owner/name``.

    Returns:
        ``(owner, name)``, without a ``.git`` suffix.

    Raises:
        ValidationError: Not a GitHub repository address.
    """
    text = uri.strip()
    found = _URL.match(text) or _SHORT.match(text)
    if not found:
        raise ValidationError(f"not a GitHub repository: {uri!r} (expected https://github.com/owner/name)")  # noqa: TRY003
    owner, name = found.group(1), found.group(2).removesuffix(".git")
    if not name or name in {".", ".."} or owner in {".", ".."}:
        raise ValidationError(f"not a GitHub repository: {uri!r}")  # noqa: TRY003
    return owner, name


def parse_target(text: str) -> tuple[bool, str]:
    """Split the argument of ``/github``: ``(trend, rest)`` for ``URI`` or ``trend [SUBJECT[;SUBJECT...]]``."""
    text = text.strip()
    word, _, rest = text.partition(" ")
    if word.lower() == "trend":
        return True, rest.strip()
    return False, text


def subjects_of(text: str) -> list[str]:
    """The subjects of a ``;`` separated list (blank ones dropped)."""
    return [s.strip() for s in text.split(";") if s.strip()]


def _plain(markdown: str) -> str:
    """README Markdown/HTML as plain text: images, badges and tags gone, links reduced to their label."""
    text = _MD_IMAGE.sub("", markdown)
    text = _MD_LINK.sub(r"\1", text)
    return _HTML_TAG.sub(" ", text)


def _repo_from(item: dict[str, Any]) -> Repo:
    """A :class:`Repo` from a GitHub API repository object.

    Raises:
        ValidationError: The object is not a repository.
    """
    try:
        owner = str(item["owner"]["login"])
        name = str(item["name"])
    except (KeyError, TypeError) as exc:
        raise ValidationError("GitHub returned an unexpected repository record") from exc  # noqa: TRY003
    topics = item.get("topics")
    return Repo(
        owner,
        name,
        " ".join(str(item.get("description") or "").split()),
        int(item.get("stargazers_count") or 0),
        str(item.get("language") or ""),
        tuple(str(t) for t in topics) if isinstance(topics, list) else (),
    )


class GithubBlacklist:
    """The repositories already posted, stored as JSON in ``<data_dir>/github_blacklist.json``."""

    def __init__(self, path: Path) -> None:
        """Bind to a file (created on the first :meth:`add`).

        Args:
            path: The JSON file.
        """
        self.path = path

    def _entries(self) -> list[dict[str, Any]]:
        """Stored entries (empty when the file does not exist yet).

        Raises:
            ConfigError: The file exists but is not a valid blacklist (treating it as empty would repeat posts).
        """  # ruff: ignore[docstring-extraneous-exception]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ConfigError(f"the GitHub blacklist {self.path} is unreadable ({exc}): fix or delete it") from exc  # noqa: TRY003
        items = data.get("repos") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ConfigError(f'the GitHub blacklist {self.path} must be {{"repos": [...]}}: fix or delete it')  # noqa: TRY003
        return [e for e in items if isinstance(e, dict)]

    def keys(self) -> set[str]:
        """The ``owner/name`` (lower case) of every blacklisted repository."""
        return {str(e["id"]).lower() for e in self._entries() if isinstance(e.get("id"), str)}

    def __contains__(self, repo: object) -> bool:
        """True when ``repo`` (a :class:`Repo`) is blacklisted."""
        return isinstance(repo, Repo) and repo.key in self.keys()

    def add(self, repo: Repo) -> None:
        """Blacklist ``repo`` (idempotent).

        Args:
            repo: The repository that was published.

        Raises:
            ConfigError: The file is unreadable or cannot be written (the repository could be posted again).
        """  # ruff: ignore[docstring-extraneous-exception]
        if repo in self:
            return
        entries = [
            *self._entries(),
            {
                "id": repo.key,
                "link": repo.link,
                "posted_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        ]
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"repos": entries}, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise ConfigError(f"cannot write the GitHub blacklist {self.path}: {exc}") from exc  # noqa: TRY003


class GithubPost:
    """Service: read a repository, summarize it and publish the summary with the repository link."""

    def __init__(
        self,
        mg: MediaGuru,
        *,
        chat_factory: Callable[[object], ChatLike] | None = None,
        http: httpx.AsyncClient | None = None,
        rng: random.Random | None = None,
    ) -> None:
        """Bind the service to a client.

        Args:
            mg: The client that publishes (its settings choose platforms, languages, tier, LLM and timeout).
            chat_factory: Builds an LLM chat from the settings (default: ``pyllmrouter``; tests inject a fake).
            http: Shared HTTP client (default: one per call).
            rng: Random source for the choice of subject (default: a fresh ``random.Random``).
        """
        self.mg = mg
        self.settings = mg.settings
        self._factory = chat_factory or default_chat
        self._http = http
        self._rng = rng or random.Random()  # noqa: S311  (not security related)
        self._resume = LinkResumePost(mg, chat_factory=chat_factory, http=http)
        self.blacklist = GithubBlacklist(self.settings.data_dir / BLACKLIST_FILE)

    def _client(self) -> httpx.AsyncClient:
        """The HTTP client (a new one when none was injected; callers close only what they opened)."""
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token := self.settings.env.get("GITHUB_TOKEN", "").strip():
            headers["Authorization"] = f"Bearer {token}"
        return self._http or httpx.AsyncClient(
            timeout=self.settings.timeout,
            headers=headers,
            follow_redirects=True,
            event_hooks={"request": [refuse_private]},
        )

    async def _json(self, http: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET an API path and parse its JSON.

        Raises:
            ValidationError: 404 (no such repository or README).
            ConfigError: Another failure (a 403 is most likely the rate limit: set ``GITHUB_TOKEN``).
        """  # ruff: ignore[docstring-extraneous-exception]
        try:
            page = await fetch_page(
                http, f"{API}{path}", cap=MAX_API_BYTES, retries=self.settings.max_retries, params=params
            )
        except ConfigError as exc:
            if "HTTP 404" in str(exc):
                raise ValidationError(f"GitHub has no {path.removeprefix('/repos/')}") from exc  # noqa: TRY003
            if "HTTP 403" in str(exc) or "HTTP 429" in str(exc):
                raise ConfigError("GitHub refused the request (rate limit?): set GITHUB_TOKEN to raise it") from exc  # noqa: TRY003
            raise
        try:
            return json.loads(decode(page))
        except ValueError as exc:
            raise ConfigError(f"GitHub returned something that is not JSON for {path}") from exc  # noqa: TRY003

    # -- 1. find --------------------------------------------------------------------------------------------------

    async def find_trending(self, subjects: Sequence[str]) -> tuple[str, Repo]:
        """A recently created, much starred repository about one of ``subjects`` that is not blacklisted.

        Args:
            subjects: The subjects; one is chosen at random, the others are tried when it has nothing new.

        Returns:
            ``(subject, repo)``.

        Raises:
            ConfigError: No subject is available, GitHub is unreachable, or the blacklist is unreadable.
            ValidationError: Every candidate of every subject is blacklisted (or there are none).
        """  # ruff: ignore[docstring-extraneous-exception]
        pool = list(subjects) or list(self.settings.common_topics)
        if not pool:
            raise ConfigError(
                'no subject: use "/github trend SUBJECT" or set [llm] common_topics = "a;b" in config.toml'
            )  # noqa: TRY003
        self._rng.shuffle(pool)
        seen = self.blacklist.keys()
        http = self._client()
        try:
            for subject in pool:
                for days in WINDOWS:
                    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
                    query = f"{subject} created:>{since} fork:false archived:false"
                    data = await self._json(
                        http,
                        "/search/repositories",
                        {"q": query, "sort": "stars", "order": "desc", "per_page": PER_PAGE},
                    )
                    items = data.get("items") if isinstance(data, dict) else None
                    for item in items if isinstance(items, list) else []:
                        repo = _repo_from(item)
                        if repo.key not in seen:
                            return subject, repo
        finally:
            if self._http is None:
                await http.aclose()
        raise ValidationError(f"no new trending GitHub repository about {'; '.join(pool)}: all are in the blacklist")  # noqa: TRY003

    # -- 2. read --------------------------------------------------------------------------------------------------

    async def read(self, uri: str) -> tuple[Repo, Document]:
        """The repository's facts and README as a document.

        Args:
            uri: The repository address (see :func:`parse_repo`).

        Returns:
            The repository and its document (``link`` = the repository link).

        Raises:
            ValidationError: Not a repository, it does not exist, or there is too little text to summarize.
            ConfigError: GitHub is unreachable or refused the request.
        """  # ruff: ignore[docstring-extraneous-exception]
        owner, name = parse_repo(uri)
        http = self._client()
        try:
            repo = _repo_from(await self._json(http, f"/repos/{owner}/{name}"))
            try:
                data = await self._json(http, f"/repos/{owner}/{name}/readme")
            except ValidationError:
                data = {}
        finally:
            if self._http is None:
                await http.aclose()
        return repo, self.document(repo, data)

    @staticmethod
    def document(repo: Repo, readme: Any) -> Document:
        """The text the LLM summarizes: the repository's facts and its README (without images, badges and links).

        Raises:
            ValidationError: Too little readable text.
        """
        body = ""
        if isinstance(readme, dict) and readme.get("encoding") == "base64" and isinstance(readme.get("content"), str):
            body = base64.b64decode(readme["content"]).decode("utf-8", "replace")
        facts = [
            f"Repository: {repo.full_name}",
            f"Description: {repo.description}" if repo.description else "",
            f"Main language: {repo.language}" if repo.language else "",
            f"Stars: {repo.stars}",
            f"Topics: {', '.join(repo.topics)}" if repo.topics else "",
        ]
        text = _clean("\n".join(f for f in facts if f) + "\n\nREADME:\n" + _plain(body))[:MAX_SOURCE_CHARS]
        if len(text) < MIN_TEXT_CHARS:
            raise ValidationError(f"{repo.link} has no README or description to summarize")  # noqa: TRY003
        title = f"{repo.full_name}: {repo.description}" if repo.description else repo.full_name
        return Document(repo.link, title[:200], text, "github")

    # -- 3. draft -------------------------------------------------------------------------------------------------

    async def prepare(self, target: str, *, trend: bool = False, thread: bool = False) -> GithubRun:
        """Steps 1-3: find and read the repository, summarize it and draft the posts (nothing is published).

        Args:
            target: The repository address, or (with ``trend``) the ``;`` separated subjects (may be empty).
            trend: Pick a trending repository about the subjects instead of reading ``target``.
            thread: Draft the X post as a thread.

        Returns:
            The run, ready for :meth:`publish`.

        Raises:
            ValidationError: No address was given, nothing new was found, or the posts cannot be made right.
        """  # ruff: ignore[docstring-extraneous-exception]
        subject = None
        if trend:
            subject, found = await self.find_trending(subjects_of(target))
            logger.info("github trend: %s for %r", found.full_name, subject)
            repo, doc = await self.read(found.link)
        else:
            if not target.strip():
                raise ValidationError("usage: /github URI  or  /github trend [SUBJECT[;SUBJECT...]]")  # noqa: TRY003
            repo, doc = await self.read(target)
        summary = await self._resume.summarize(doc)
        extra, drafts = HASHTAG_RULES, []
        for attempt in (1, 2):
            drafts = await self._resume.draft(doc, summary, thread=thread, extra=extra)
            bad = [d for d in drafts if not MIN_TAGS <= len(_HASHTAG.findall(d.text)) <= MAX_TAGS]
            if not bad:
                break
            if attempt == 2:  # noqa: PLR2004
                raise ValidationError(  # noqa: TRY003
                    f"the posts need {MIN_TAGS} to {MAX_TAGS} hashtags: "
                    + ", ".join(f"{d.platform}{f'/{d.language}' if d.language else ''}" for d in bad)
                )
            extra = f"{HASHTAG_RULES} A previous attempt had the wrong number of hashtags: count them."
        return GithubRun(repo, doc, summary, drafts, subject=subject)

    # -- 4. publish -----------------------------------------------------------------------------------------------

    async def publish(
        self,
        run: GithubRun,
        *,
        dry_run: bool = False,
        confirm: Callable[[GithubRun], bool] | None = None,
        image: PostImage | None = None,
    ) -> GithubRun:
        """Publish the drafts and blacklist the repository when at least one platform accepted a post.

        Args:
            run: The prepared run.
            dry_run: Validate against the platforms and send nothing (nothing is blacklisted).
            confirm: Asked once before sending; returning False publishes nothing.
            image: Attached to every post.

        Returns:
            The run with ``results`` (and ``published``) filled in.
        """
        if not dry_run and confirm is not None and not confirm(run):
            return run
        results = await publish_drafts(self.mg, run.drafts, dry_run=dry_run, image=image)
        accepted = not dry_run and any(r.ok for _, answers in results for r in answers)
        warning = None
        if accepted:
            try:
                self.blacklist.add(run.repo)
            except ConfigError as exc:  # the posts are out: report them, and say the blacklist is stale
                warning = str(exc)
                logger.warning("posts were published but the blacklist was not updated: %s", exc)
        return replace(run, published=accepted, results=results, warning=warning)

    async def arun(
        self,
        target: str,
        *,
        trend: bool = False,
        dry_run: bool = False,
        thread: bool = False,
        with_image: bool = False,
        confirm: Callable[[GithubRun], bool] | None = None,
    ) -> GithubRun:
        """The whole pipeline: :meth:`prepare` then :meth:`publish`.

        Args:
            target: The repository address, or (with ``trend``) the ``;`` separated subjects.
            trend: Pick a trending repository about the subjects.
            dry_run: Stop short of sending.
            thread: Draft the X post as a thread.
            with_image: Attach one generated image to every post when ``[llm] image`` is on.
            confirm: Asked once before sending.

        Returns:
            The finished run.
        """
        run = await self.prepare(target, trend=trend, thread=thread)
        image = await try_make_image(self.settings, run.drafts) if with_image and not dry_run else None
        return await self.publish(run, dry_run=dry_run, confirm=confirm, image=image)
