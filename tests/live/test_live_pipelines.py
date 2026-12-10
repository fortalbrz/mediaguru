"""Live dry runs of the chat pipelines ``/arxiv``, ``/common_topic``, ``/resume <link>`` and ``/scheduler``.

The proofreader is on and images are off (``create_image=False``). Everything is real except the final send: arXiv
(search and PDF download), the Google Drive file, the X post (through X's oEmbed endpoint), a web page, ``pdfreader``,
the configured LLM (through ``pyllmrouter``) and the platforms' own validation (credentials, token, limits), all with
``dry_run=True``: **nothing is posted and nothing is blacklisted**. Each test spends LLM calls: a selection (arXiv
only), a summary, the drafts, one review per platform and, when a reviewer finds something, a revision.

Prerequisites: ``pip install "mediaguru[arxiv]"``, a usable LLM provider (``[llm]`` or ``pyllmrouter``'s variables),
and X and LinkedIn credentials plus an authorized token for each (a dry run still checks them). A missing prerequisite
skips. The Google Drive file must be shared with "anyone with the link", and the X post and the web page must be
readable from this machine; when one is not, that test skips.

Run: ``uv run pytest -m live --no-cov -s tests/live/test_live_pipelines.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import date, datetime, time
from typing import Any

import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.config import ScheduleEntry
from mediaguru.drafting import DEFAULT_PROOFREADER_PROMPT, Draft, default_chat
from mediaguru.errors import ConfigError, ValidationError
from mediaguru.pipelines.arxiv import BLACKLIST_FILE, ArxivResumePost, ArxivRun
from mediaguru.pipelines.common_topic import CommonTopicPost, CommonTopicRun
from mediaguru.pipelines.link_resume import SUMMARY_SYSTEM, LinkResumePost, LinkResumeRun
from mediaguru.pipelines.scheduler import SchedulerPost

pytestmark = pytest.mark.live

DRIVE_LINK = "https://drive.google.com/file/d/16yhjlbcGCm2BBA_OMc97tF05XbxDR3RB/view"
X_POST_LINK = "https://x.com/HuggingModels/status/2129668957653410064?s=08"
WEB_LINK = "https://arxiv.org/abs/1706.03762"
UNREADABLE = ("did not return the post", "no readable text")  # the only read errors that skip a /resume test
_URL = re.compile(r"https?://[^\s)\]>\"']+")
TOPICS = ("market risk management", "position sizing and drawdowns", "why backtests overfit")


class RecordedChat:
    """A real ``pyllmrouter`` chat that remembers its system prompt, what it was asked and what it answered."""

    def __init__(self, chat: Any) -> None:
        self.chat = chat
        self.system = ""
        self.prompts: list[str] = []
        self.replies: list[str] = []

    def set_system_message(self, text: str) -> None:
        self.system = text
        self.chat.set_system_message(text)

    async def achat(self, prompt: str) -> str:
        self.prompts.append(prompt)
        reply = await self.chat.achat(prompt)
        self.replies.append(reply)
        return reply


class Recorder:
    """A chat factory that keeps every chat the pipeline creates."""

    def __init__(self) -> None:
        self.chats: list[RecordedChat] = []

    def __call__(self, settings: Settings) -> RecordedChat:
        chat = RecordedChat(default_chat(settings))
        self.chats.append(chat)
        return chat

    @property
    def reviewers(self) -> list[RecordedChat]:
        """The proofreader chats.

        Their persona is the configurable ``proofreader_prompt``, so they are told apart by the code-owned reply
        format and limit that ``drafting`` always appends.
        """
        return [c for c in self.chats if "Hard limit:" in c.system and "reply with exactly: NO ISSUES" in c.system]

    @property
    def authors(self) -> list[RecordedChat]:
        return [
            c for c in self.chats if c.system.startswith("You write social media posts from the user's instructions")
        ]


@pytest.fixture(scope="module")
def pipeline_mg(live_settings: Settings, live_mg: MediaGuru) -> MediaGuru:
    """A client with ``proofreader = true``, no image and a working LLM, or skip."""
    pytest.importorskip("pyllmrouter", reason='pip install "mediaguru[llm]"')
    pytest.importorskip("pypdf", reason='pip install "mediaguru[arxiv]"')
    settings = dataclasses.replace(live_settings, proofreader=True, create_image=False, common_topics=TOPICS)
    try:  # one tiny real call: a provider can be detected yet unusable (e.g. a CLI that is not signed in)
        chat = default_chat(settings)
        asyncio.run(chat.achat("Reply with the single word OK."))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no usable LLM provider: {exc}")
    return MediaGuru(settings, store=live_mg.store)


@pytest.fixture
def both_platforms(pipeline_mg: MediaGuru, x_mg: MediaGuru, linkedin_mg: MediaGuru) -> MediaGuru:
    """The pipeline client, once X and LinkedIn are both ready (a dry run still checks credentials and tokens)."""
    return pipeline_mg


def check_drafts(drafts: list[Draft], mg: MediaGuru, *, link: str | None = None) -> None:
    """Every draft is publishable, within its limit, and (when asked) carries the link."""
    s = mg.settings
    slots = [(lang, p) for lang in s.languages or (None,) for p in ("linkedin", "x") if p in s.platforms]
    assert [(d.language, d.platform) for d in drafts] == slots
    for d in drafts:
        assert d.text.strip(), d
        assert d.ok, d.problems
        assert d.length <= d.limit
        if link:
            assert link in d.text, f"{d.platform}/{d.language} lacks the link"
            assert d.parts[-1].find(link) >= 0 if d.thread else True


def check_dry_results(run: ArxivRun | CommonTopicRun | LinkResumeRun) -> None:
    """Every platform answered the dry run with ok and nothing was published."""
    assert not run.published
    assert len(run.results) == len(run.drafts)
    answers = [r for _, rs in run.results for r in rs]
    assert answers
    assert all(r.ok and r.dry_run for r in answers), [(r.platform, r.error) for r in answers if not r.ok]
    assert all(not r.id and not r.url for r in answers)


def check_proofreader(recorder: Recorder, mg: MediaGuru) -> None:
    """The adversarial review really took part: one reviewer per platform, and its findings reached the author."""
    platforms = [p for p in ("linkedin", "x") if p in mg.settings.platforms]
    assert len(recorder.reviewers) == len(platforms), [c.system[:80] for c in recorder.chats]
    for reviewer in recorder.reviewers:
        assert reviewer.prompts
        assert reviewer.prompts[0].startswith("Review this draft:")
        assert (mg.settings.proofreader_prompt or DEFAULT_PROOFREADER_PROMPT) in reviewer.system
        assert reviewer.replies
    findings = [r for c in recorder.reviewers for r in c.replies if r.strip().upper().rstrip(".! ") != "NO ISSUES"]
    revisions = [p for a in recorder.authors for p in a.prompts if "adversarial reviewer" in p]
    assert bool(findings) == bool(revisions), "reviewer findings must trigger exactly one revision of the author"
    assert len(revisions) <= 1
    for finding in findings[:1]:
        assert finding.strip()[:40] in revisions[0] or any(f.strip()[:40] in revisions[0] for f in findings)


def skip_if_unreachable(exc: ConfigError) -> None:
    """The Drive file is outside this repository's control: skip rather than fail when it cannot be fetched."""
    text = str(exc)
    if "did not return a PDF" in text or "failed" in text or "too large" in text:
        pytest.skip(f"the Google Drive file is not reachable as a PDF: {text}")
    raise exc


# -- /arxiv ---------------------------------------------------------------------------------------------------------


async def test_live_arxiv_dry_run(both_platforms: MediaGuru) -> None:
    """``/arxiv dry``: search, LLM choice, PDF download, ~4000-character summary, reviewed posts, dry-run validation."""
    mg = both_platforms
    recorder = Recorder()
    svc = ArxivResumePost(mg, chat_factory=recorder)  # type: ignore[arg-type]
    before = svc.blacklist.ids()
    run = await svc.arun(dry_run=True)
    target = mg.settings.arxiv_summary_chars
    assert run.article.id
    assert run.article.id not in before  # a search never offers a blacklisted paper
    assert run.article.title
    assert run.pdf.is_file()
    assert run.pdf.read_bytes().startswith(b"%PDF")
    assert 0.5 * target <= len(run.summary) <= 1.6 * target, len(run.summary)
    assert run.pdf.with_suffix(".summary.txt").read_text(encoding="utf-8") == run.summary
    check_drafts(run.drafts, mg, link=run.article.pdf_url)
    check_dry_results(run)
    check_proofreader(recorder, mg)
    assert svc.blacklist.ids() == before  # a dry run never blacklists
    selection = [c for c in recorder.chats if "research lead" in c.system]
    assert len(selection) == 1
    assert run.article.id in selection[0].prompts[0]


# -- /arxiv <link> --------------------------------------------------------------------------------------------------


async def test_live_arxiv_google_drive_link_dry_run(both_platforms: MediaGuru) -> None:
    """``/arxiv dry <Google Drive link>``: that file is downloaded and summarized; the posts carry the Drive link."""
    mg = both_platforms
    recorder = Recorder()
    svc = ArxivResumePost(mg, chat_factory=recorder)  # type: ignore[arg-type]
    before = svc.blacklist.ids()
    try:
        run = await svc.arun(link=DRIVE_LINK, dry_run=True)
    except ConfigError as exc:
        skip_if_unreachable(exc)
        raise
    assert run.article.id == "drive-16yhjlbcGCm2BBA_OMc97tF05XbxDR3RB"
    assert run.article.pdf_url == DRIVE_LINK
    assert run.reason == "chosen by you"
    assert run.article.title
    assert run.pdf.read_bytes().startswith(b"%PDF")
    assert run.summary.strip()
    check_drafts(run.drafts, mg, link=DRIVE_LINK)
    check_dry_results(run)
    check_proofreader(recorder, mg)
    assert svc.blacklist.ids() == before
    assert not [c for c in recorder.chats if "research lead" in c.system], "an explicit link skips the selection"


# -- /common_topic --------------------------------------------------------------------------------------------------


async def test_live_common_topic_dry_run(both_platforms: MediaGuru) -> None:
    """``/common_topic dry``: a random configured topic, reviewed posts about it, dry-run validation."""
    mg = both_platforms
    recorder = Recorder()
    svc = CommonTopicPost(mg, chat_factory=recorder)  # type: ignore[arg-type]
    run = await svc.arun(dry_run=True)
    assert run.topic in TOPICS
    check_drafts(run.drafts, mg)
    check_dry_results(run)
    check_proofreader(recorder, mg)
    assert run.topic in recorder.authors[0].prompts[0]


async def test_live_common_topic_thread_mode_dry_run(both_platforms: MediaGuru) -> None:
    """``/thread on`` then ``/common_topic dry``: the X post is a reviewed thread of tweets, each within the limit."""
    mg = both_platforms
    recorder = Recorder()
    svc = CommonTopicPost(mg, chat_factory=recorder)  # type: ignore[arg-type]
    run = await svc.arun(dry_run=True, thread=True)
    x = next(d for d in run.drafts if d.platform == "x")
    assert x.thread
    assert len(x.parts) >= 2
    check_drafts(run.drafts, mg)
    check_dry_results(run)
    check_proofreader(recorder, mg)


# -- /resume <link> -------------------------------------------------------------------------------------------------


async def resume_dry_run(mg: MediaGuru, link: str, recorder: Recorder) -> LinkResumeRun:
    """``/resume dry <link>``, skipping when the source cannot be read from this machine (anything else fails)."""
    svc = LinkResumePost(mg, chat_factory=recorder)  # type: ignore[arg-type]
    try:  # only the download is allowed to skip: an LLM or platform problem later on must fail the test
        await svc.read(link)
    except ConfigError as exc:  # the download failed (network blocked, HTTP error, too large)
        pytest.skip(f"{link} could not be downloaded from this machine: {exc}")
    except ValidationError as exc:
        if not any(mark in str(exc) for mark in UNREADABLE):
            raise
        pytest.skip(f"{link} has nothing readable (deleted, protected or too short?): {exc}")
    return await svc.arun(link, dry_run=True)


def check_resume(run: LinkResumeRun, recorder: Recorder, mg: MediaGuru, link: str, kind: str) -> None:
    """A resume run: what was read, one summary, posts carrying only the original link, nothing sent or blacklisted."""
    assert run.document.link == link  # exactly as typed, query string included
    assert run.document.kind == kind
    assert run.document.text.strip()
    assert not _URL.search(run.document.text)  # links are removed from the source text
    assert run.summary.strip()
    assert [c for c in recorder.chats if c.system == SUMMARY_SYSTEM and len(c.prompts) >= 1]
    assert len([c for c in recorder.chats if c.system == SUMMARY_SYSTEM]) == 1
    check_drafts(run.drafts, mg, link=link)
    for d in run.drafts:
        text = d.parts[-1] if d.thread else d.text  # a thread carries the link on its last tweet
        assert {u.rstrip(".,;") for u in _URL.findall(d.text)} == {link}, f"{d.platform}/{d.language}: {d.text}"
        head, _, tail = text.partition(link)
        assert head.strip(), "the link comes after the text"
        assert all(word.startswith("#") for word in tail.split()), f"only hashtags follow the link: {tail!r}"
    check_dry_results(run)
    check_proofreader(recorder, mg)


async def test_live_resume_x_post_dry_run(both_platforms: MediaGuru) -> None:
    """``/resume dry <X post>``: the post is read through oEmbed, summarized and posted with its own link, reviewed."""
    mg = both_platforms
    recorder = Recorder()
    blacklist = mg.settings.data_dir / BLACKLIST_FILE
    before = blacklist.read_bytes() if blacklist.exists() else None
    run = await resume_dry_run(mg, X_POST_LINK, recorder)
    check_resume(run, recorder, mg, X_POST_LINK, "x-post")
    assert run.document.title.startswith("Post by ")
    assert (blacklist.read_bytes() if blacklist.exists() else None) == before  # /resume never blacklists


async def test_live_resume_web_page_dry_run(both_platforms: MediaGuru) -> None:
    """``/resume dry <web page>``: an ordinary HTML page is read, summarized and posted with its own link, reviewed."""
    mg = both_platforms
    recorder = Recorder()
    run = await resume_dry_run(mg, WEB_LINK, recorder)
    check_resume(run, recorder, mg, WEB_LINK, "html")
    assert run.document.title


# -- /scheduler DAYS ------------------------------------------------------------------------------------------------


async def test_live_scheduler_dry_run(both_platforms: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    """``/scheduler dry 1``: a /common_topic and an /arxiv entry run at once through the real pipelines, reviewed."""
    entries = (ScheduleEntry(time(23, 58), "/common_topic"), ScheduleEntry(time(23, 59), "/arxiv"))
    mg = MediaGuru(dataclasses.replace(both_platforms.settings, scheduler=entries), store=both_platforms.store)
    topic_chats, arxiv_chats = Recorder(), Recorder()
    monkeypatch.setattr("mediaguru.pipelines.common_topic.default_chat", topic_chats)  # the default runners use these
    monkeypatch.setattr("mediaguru.pipelines.arxiv.default_chat", arxiv_chats)
    today = date.today()
    clock = datetime.combine(today, time(0, 1))  # before both entries, whatever the real time is

    async def never_sleep(seconds: float) -> None:  # noqa: RUF029  (must be awaitable)
        raise AssertionError(f"a dry run must not wait ({seconds} s)")

    blacklist = ArxivResumePost(mg).blacklist
    before = blacklist.ids()
    scheduler = SchedulerPost(mg, now=lambda: clock, sleep=never_sleep)
    run = await scheduler.arun(1, dry_run=True)

    assert [(p.when, p.post) for p in run.plan] == [
        (datetime.combine(today, time(23, 58)), "/common_topic"),
        (datetime.combine(today, time(23, 59)), "/arxiv"),
    ]
    assert len(run.results) == 2
    assert run.ok
    assert [r.item.post for r in run.results] == ["/common_topic", "/arxiv"]
    topic, article = (r.run for r in run.results)
    assert all(r.error is None and r.ok for r in run.results), [r.error for r in run.results]
    assert isinstance(topic, CommonTopicRun)
    assert isinstance(article, ArxivRun)
    assert topic.topic in TOPICS
    check_drafts(topic.drafts, mg)
    check_dry_results(topic)
    check_proofreader(topic_chats, mg)
    assert article.article.id
    assert article.article.id not in before
    check_drafts(article.drafts, mg, link=article.article.pdf_url)
    check_dry_results(article)
    check_proofreader(arxiv_chats, mg)
    assert blacklist.ids() == before  # a dry run never blacklists
