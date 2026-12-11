"""``mediaguru serve app``: the web chat (no network; the LLM is a script, the platforms are fakes)."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mediaguru import MediaGuru, Settings
from mediaguru.drafting import DraftSession, TalkSession
from mediaguru.server import serve as serve_mod, webchat
from mediaguru.server.webchat import create_app, render
from mediaguru.tokens import TokenStore
from tests.server import make_fake_mg

SID = "session-0001"
REPLY = "===LINKEDIN===\nHello **world** from LinkedIn\n===X===\nHi from X"


class ScriptChat:
    """Replies with ``REPLY`` to every prompt."""

    def set_system_message(self, text: str, /) -> None:
        self.system = text

    async def achat(self, prompt: str, /) -> str:  # noqa: ARG002
        return REPLY


@pytest.fixture
def mg(settings: Settings, authorized: TokenStore) -> MediaGuru:
    return make_fake_mg(settings, authorized)


@pytest.fixture
def client(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(webchat, "DraftSession", lambda s: DraftSession(s, lambda _: ScriptChat()))
    return TestClient(create_app(mg), base_url="http://localhost")


def send(client: TestClient, text: str, sid: str = SID) -> list[dict[str, Any]]:
    r = client.post("/api/send", json={"session": sid, "text": text})
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def test_render_escapes_html_blocks_bad_links_and_renders_tables() -> None:
    html = render(
        "| a | b |\n|--|--|\n| 1 | 2 |\n\n<script>alert(1)</script> [x](javascript:alert(1)) [ok](https://e.com)"
    )
    assert "<table>" in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert 'href="javascript' not in html
    assert 'href="https://e.com" target="_blank" rel="noopener noreferrer nofollow"' in html


def test_page_is_served_with_security_headers(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert "mediaguru chat" in r.text
    assert "{{INFO}}" not in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_health_and_foreign_host_and_origin_are_refused(client: TestClient) -> None:
    assert client.get("/health").json()["ok"] is True
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    r = client.post("/api/send", json={"session": SID, "text": "/help"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


def test_help_is_a_rendered_table(client: TestClient) -> None:
    msgs = send(client, "/help")
    assert msgs[0]["role"] == "user"
    assert "<table>" in msgs[1]["html"]
    assert "/scheduler" in msgs[1]["html"]


def test_backslash_commands_work(client: TestClient) -> None:
    assert "<table>" in send(client, "\\help")[1]["html"]


def test_unknown_command(client: TestClient) -> None:
    assert send(client, "/nope")[1]["role"] == "error"


def test_free_text_is_plain_conversation_not_drafting(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(_self: TalkSession, text: str) -> str:  # ruff: ignore[unused-async]
        return f"echo {text}"

    monkeypatch.setattr(TalkSession, "atalk", fake)
    msgs = send(client, "hi")
    assert msgs[1]["role"] == "assistant"
    assert "echo hi" in msgs[1]["text"]
    assert "drafts" not in msgs[1]
    assert "usage" in send(client, "/write")[-1]["text"]


def test_drafting_returns_cards_with_markdown_html(client: TestClient) -> None:
    msgs = send(client, "/write write about risk")
    drafts = msgs[1]["drafts"]
    assert {d["platform"] for d in drafts} == {"linkedin", "x"}
    li = next(d for d in drafts if d["platform"] == "linkedin")
    assert "<strong>world</strong>" in li["html"]
    assert li["text"].startswith("Hello **world**")


def test_post_without_drafts_and_with_unknown_filter(client: TestClient) -> None:
    assert "nothing drafted" in send(client, "/post")[1]["text"]
    send(client, "/write write")
    assert "no draft matches" in send(client, "/dry zz")[1]["text"]


def test_dry_run_validates_and_post_publishes(client: TestClient, mg: MediaGuru) -> None:
    send(client, "/write write")
    dry = send(client, "/dry")[1]
    assert dry["role"] == "assistant"
    assert "dry-run" in dry["text"]
    sent = send(client, "/post x")[1]
    assert "**x**" in sent["text"]
    assert "dry-run" not in sent["text"]


def test_post_blocked_when_a_draft_is_invalid(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        webchat, "DraftSession", lambda s: DraftSession(s, lambda _: type("C", (ScriptChat,), {"achat": _long})())
    )
    send(client, "/write write")
    r = send(client, "/post")[1]
    assert r["role"] == "error"
    assert "nothing sent" in r["text"]


async def _long(self: object, prompt: str, /) -> str:  # noqa: ARG001, RUF029
    return "===LINKEDIN===\n" + "a" * 4000 + "\n===X===\nHi"


def test_thread_toggle(client: TestClient) -> None:
    assert "a thread" in send(client, "/thread on")[1]["text"]
    assert "single post" in send(client, "/thread off")[1]["text"]
    assert "a thread" in send(client, "/thread")[1]["text"]


def test_image_commands_and_serving(client: TestClient, tmp_path: Path) -> None:
    assert "none" in send(client, "/image")[1]["text"]
    pic = tmp_path / "p.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    msg = send(client, f"/image {pic}")[1]
    assert msg["image"] == f"/image/{SID}/0"
    served = client.get(msg["image"])
    assert served.status_code == 200
    assert served.content.startswith(b"\x89PNG")
    assert "removed" in send(client, "/image off")[1]["text"]
    assert send(client, f"/image {tmp_path / 'missing.png'}")[1]["role"] == "error"


def test_image_endpoint_serves_only_registered_images(client: TestClient, tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    assert client.get(f"/image/{SID}/0").status_code == 404
    send(client, f"/image {secret}")  # attached, but not an image: never served
    assert client.get(f"/image/{SID}/0").status_code == 404
    assert client.get("/image/bad!/0").status_code == 404
    assert client.get(f"/image/{SID}/-1").status_code == 404


def test_image_gen_uses_the_generator(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mediaguru import images  # noqa: PLC0415

    pic = tmp_path / "g.png"
    pic.write_bytes(b"\x89PNG")

    async def fake(settings: Settings, prompt: str, **_: Any) -> images.GeneratedFile:  # noqa: ARG001, RUF029
        return images.GeneratedFile(pic, "prov", "mod", prompt)

    monkeypatch.setattr(images, "agenerate_image", fake)
    msg = send(client, "/image gen a cat")[1]
    assert msg["image"].startswith(f"/image/{SID}/")
    assert "prov/mod" in msg["text"]
    assert client.get(msg["image"]).status_code == 200


def test_polling_and_validation(client: TestClient) -> None:
    send(client, "/help")
    assert len(client.get("/api/messages", params={"session": SID, "since": 1}).json()["messages"]) == 1
    assert client.get("/api/messages", params={"session": "!"}).status_code == 422
    assert client.post("/api/send", json={"session": "!", "text": "x"}).status_code == 422
    assert client.post("/api/send", content=b"nope").status_code == 400
    assert client.post("/api/stop", json={"session": SID}).json()["ok"] is True
    assert client.post("/api/stop", json={"session": "!"}).status_code == 422


def test_sessions_are_isolated_and_capped(client: TestClient) -> None:
    send(client, "/thread on", "aaaaaaaa")
    assert client.get("/api/messages", params={"session": "aaaaaaaa"}).json()["messages"][1]["text"].endswith("thread")
    assert "a thread" in send(client, "/thread", "bbbbbbbb")[1]["text"]
    assert client.get("/api/messages", params={"session": "cccccccc"}).json()["messages"] == []
    for i in range(webchat.MAX_SESSIONS + 3):
        send(client, "/help", f"session-{i:04d}")
    # the oldest session was evicted: it starts empty again
    assert client.get("/api/messages", params={"session": "aaaaaaaa"}).json()["messages"] == []


def test_api_key_guard_and_cookie(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    keyed = dataclasses.replace(mg.settings, env={**mg.settings.env, "MEDIAGURU_API_KEY": "k3y"})
    c = TestClient(create_app(mg, keyed), base_url="http://localhost", follow_redirects=False)
    assert c.get("/").status_code == 401
    assert c.get("/health").status_code == 200
    assert c.get("/api/messages", params={"session": SID}, headers={"authorization": "Bearer k3y"}).status_code == 200
    assert c.get("/?key=wrong").status_code == 401
    r = c.get("/?key=k3y")
    assert r.status_code == 303
    assert "HttpOnly" in r.headers["set-cookie"]
    assert c.get("/").status_code == 200  # the cookie is kept


async def test_common_topic_pipeline_two_step(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    from mediaguru.pipelines import common_topic  # noqa: PLC0415

    class Svc:
        def __init__(self, _: MediaGuru) -> None: ...

        def pick(self) -> str:
            return "risk"

        async def draft(self, topic: str, *, thread: bool = False, trend: str | None = None) -> list[Any]:  # noqa: ARG002
            return await DraftSession(mg.settings, lambda _: ScriptChat()).adraft(topic)

        async def publish(self, prepared: Any, *, dry_run: bool, confirm: Any, image: Any = None) -> Any:  # noqa: ARG002
            return common_topic.CommonTopicRun(prepared.topic, prepared.drafts, not dry_run, [])

    monkeypatch.setattr(common_topic, "CommonTopicPost", Svc)
    await chat.handle(s, "/common_topic")
    assert s.pending is not None
    assert s.messages[-1]["pending"] == "Publish 2 posts"
    await chat.handle(s, "/post")
    assert s.pending is None
    await chat.handle(s, "/common_topic dry")
    assert s.pending is None
    await chat.handle(s, "/common_topic x y")
    assert "usage" in s.messages[-1]["text"]
    await chat.handle(s, "/common_topic hot")
    assert "usage" in s.messages[-1]["text"]


@pytest.mark.parametrize(("made", "attached"), [(True, True), (False, False)])
async def test_pipeline_posts_get_the_image_when_it_is_on_and_go_without_it_when_it_fails(
    mg: MediaGuru, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, made: bool, attached: bool
) -> None:
    from mediaguru.pipelines import common_topic  # noqa: PLC0415
    from mediaguru.pipelines.publishing import PostImage  # noqa: PLC0415

    got: list[Any] = []
    pic = PostImage(tmp_path / "i.png", "alt")

    class Svc:
        def __init__(self, _: MediaGuru) -> None: ...

        def pick(self) -> str:
            return "risk"

        async def draft(self, topic: str, *, thread: bool = False, trend: str | None = None) -> list[Any]:  # noqa: ARG002
            return await DraftSession(mg.settings, lambda _: ScriptChat()).adraft(topic)

        async def publish(self, prepared: Any, *, dry_run: bool, confirm: Any, image: Any = None) -> Any:  # noqa: ARG002
            got.append(image)
            return common_topic.CommonTopicRun(prepared.topic, prepared.drafts, not dry_run, [])

    async def fake_image(settings: object, drafts: list[Any]) -> PostImage | None:  # noqa: ARG001
        await asyncio.sleep(0)
        return pic if made else None

    monkeypatch.setattr(common_topic, "CommonTopicPost", Svc)
    monkeypatch.setattr(webchat, "try_make_image", fake_image)
    monkeypatch.setattr(mg, "settings", dataclasses.replace(mg.settings, create_image=True))
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/common_topic")
    await chat.handle(s, "/post")
    await chat.handle(s, "/common_topic dry")
    assert got == [pic if attached else None, None]  # a dry run makes no image


async def test_resume_usage_and_errors(mg: MediaGuru) -> None:
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/resume")
    assert "usage" in s.messages[-1]["text"]
    await chat.handle(s, "/resume ftp://nope")
    assert s.messages[-1]["role"] == "error"


async def test_scheduler_usage_and_empty_plan(mg: MediaGuru) -> None:
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler")
    assert "usage" in s.messages[-1]["text"]
    await chat.handle(s, "/scheduler 99999")
    assert "usage" in s.messages[-1]["text"]
    await chat.handle(s, "/scheduler 1")  # no ``scheduler`` setting: a clear error, nothing runs
    assert s.messages[-1]["role"] == "error"
    assert s.pending is None


async def test_scheduler_confirm_runs_in_background(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime  # noqa: PLC0415

    from mediaguru.pipelines import scheduler as sched  # noqa: PLC0415

    item = sched.ScheduledPost(datetime(2030, 1, 1, 7, 0), "/common_topic")  # noqa: DTZ001

    class Svc:
        def __init__(self, _: MediaGuru, **__: Any) -> None: ...

        def plan(self, days: int) -> list[Any]:  # noqa: ARG002
            return [item]

        async def arun(self, days: int, *, plan: Any, on_result: Any, **_: Any) -> Any:  # noqa: ARG002
            on_result(sched.ScheduledResult(item, error="boom"))
            return sched.SchedulerRun(plan=list(plan), results=[])

    monkeypatch.setattr(sched, "SchedulerPost", Svc)
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler 1")
    assert s.pending is not None
    assert "2030-01-01 07:00" in s.messages[-1]["html"]
    await chat.handle(s, "/post")
    for task in list(s.background):
        await task
    texts = " ".join(m["text"] for m in s.messages)
    assert "boom" in texts
    assert "scheduler finished" in texts


async def test_scheduler_shows_saved_and_validated_posts(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime  # noqa: PLC0415

    from mediaguru.drafting import Draft  # noqa: PLC0415
    from mediaguru.models import PostResult  # noqa: PLC0415
    from mediaguru.pipelines import scheduler as sched  # noqa: PLC0415
    from mediaguru.scheduled_posts import SavedPost  # noqa: PLC0415

    item = sched.ScheduledPost(datetime(2030, 1, 1, 7, 0), "/arxiv")  # noqa: DTZ001
    draft = Draft("x", None, "hello", 5, 280)
    saved = SavedPost("id", item.when, "A paper", (draft,), None, None, item.when)
    started: list[Any] = []

    class Svc:
        def __init__(self, _: MediaGuru, **__: Any) -> None: ...

        def plan(self, days: int) -> list[Any]:  # noqa: ARG002
            return [item]

        async def arun(self, days: int, *, plan: Any, dry_run: bool, on_start: Any, on_result: Any, **_: Any) -> Any:  # noqa: ARG002
            on_start(item)
            started.append(item)
            if dry_run:
                result = sched.ScheduledResult(item, results=[(draft, [PostResult("x", ok=True, dry_run=True)])])
            else:
                result = sched.ScheduledResult(item, saved, warning="cannot write the arXiv blacklist")
            on_result(result)
            return sched.SchedulerRun(plan=list(plan), results=[result])

    monkeypatch.setattr(sched, "SchedulerPost", Svc)
    chat = webchat.Chat(mg)
    for line in ("/scheduler 1", "/post", "/scheduler dry 1"):
        s = chat.session(SID)
        await chat.handle(s, line)
        for task in list(s.background):
            await task
    texts = " ".join(m["text"] for m in s.messages)
    assert "drafting 2030-01-01 07:00 `/arxiv`" in texts
    assert "**A paper** saved for 2030-01-01 07:00; `run_scheduler` publishes it" in texts
    assert "warning: cannot write the arXiv blacklist" in texts
    assert "validating 2030-01-01 07:00 `/arxiv`" in texts
    assert len(started) == 2


def fixed_scheduler(monkeypatch: pytest.MonkeyPatch, *posts: str, hang: asyncio.Event | None = None) -> None:
    """The real ``SchedulerPost`` with a fixed clock, ``posts`` at 07:00, 08:00... and a fake ``/write`` runner.

    With ``hang``, the second post sets it and then never finishes (so ``/stop`` can cancel it mid-run).
    """
    from datetime import datetime, time  # noqa: PLC0415

    from mediaguru.config import ScheduleEntry  # noqa: PLC0415
    from mediaguru.drafting import Draft  # noqa: PLC0415
    from mediaguru.pipelines import scheduler as sched  # noqa: PLC0415

    calls: list[bool] = []

    async def write(thread: bool) -> sched.Prepared:  # noqa: FBT001
        calls.append(thread)
        if hang is not None and len(calls) == 2:  # noqa: PLR2004
            hang.set()
            await asyncio.Event().wait()
        return sched.Prepared("risk", [Draft("x", None, "hello world", 11, 280)])

    real = sched.SchedulerPost
    entries = tuple(ScheduleEntry(time(7 + i, 0), p) for i, p in enumerate(posts))

    class Fixed(real):  # type: ignore[valid-type, misc]
        def __init__(self, mg: MediaGuru, **kw: Any) -> None:
            clock = datetime(2030, 1, 1, 6, 0)  # noqa: DTZ001
            super().__init__(mg, schedule=entries, runners={"/write": write}, now=lambda: clock, **kw)

    monkeypatch.setattr(sched, "SchedulerPost", Fixed)


async def finish(s: webchat.Session) -> None:
    """Wait for the background scheduler of ``s``."""
    for task in list(s.background):
        await task


async def test_scheduler_then_dry_validates_and_saves_nothing(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    from mediaguru.scheduled_posts import ScheduledStore  # noqa: PLC0415

    fixed_scheduler(monkeypatch, "/write risk")
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler 1")
    await chat.handle(s, "/dry")
    await finish(s)
    assert ScheduledStore(mg.settings.data_dir).pending() == []
    texts = " ".join(m["text"] for m in s.messages)
    assert "validating 2030-01-01 07:00" in texts
    assert "drafting 2030" not in texts
    assert "scheduler finished: 1/1 posts OK (dry run, nothing saved)" in texts


async def test_scheduler_then_post_saves_for_run_scheduler(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    from mediaguru.scheduled_posts import ScheduledStore  # noqa: PLC0415

    fixed_scheduler(monkeypatch, "/write risk")
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler 1")
    assert s.pending is not None
    assert s.pending.label == "Draft and save these 1 posts for run_scheduler to publish"
    await chat.handle(s, "/post")
    await finish(s)
    (saved,) = ScheduledStore(mg.settings.data_dir).pending()
    assert (saved.subject, saved.when.hour) == ("risk", 7)
    texts = " ".join(m["text"] for m in s.messages)
    assert "drafting and saving the posts for `run_scheduler`" in texts
    assert "scheduler finished: 1 posts saved; start `run_scheduler` to publish them" in texts


async def test_stop_says_the_saved_posts_are_still_published(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    from mediaguru.scheduled_posts import ScheduledStore  # noqa: PLC0415

    hang = asyncio.Event()
    fixed_scheduler(monkeypatch, "/write risk", "/write more", hang=hang)
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler 1")
    await chat.handle(s, "/post")
    await hang.wait()  # the first post is saved, the second is being drafted
    tasks = list(s.background)
    await chat.handle(s, "/stop")
    for task in tasks:
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(ScheduledStore(mg.settings.data_dir).pending()) == 1
    texts = " ".join(m["text"] for m in s.messages)
    assert "the 1 posts already saved stay saved and `run_scheduler` will still publish them" in texts


async def test_stop_during_a_dry_run_says_nothing_was_saved(mg: MediaGuru, monkeypatch: pytest.MonkeyPatch) -> None:
    hang = asyncio.Event()
    fixed_scheduler(monkeypatch, "/write risk", "/write more", hang=hang)
    chat = webchat.Chat(mg)
    s = chat.session(SID)
    await chat.handle(s, "/scheduler dry 1")
    await hang.wait()
    tasks = list(s.background)
    await chat.handle(s, "/stop")
    for task in tasks:
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "scheduler stopped (dry run, nothing saved)" in " ".join(m["text"] for m in s.messages)


def test_stop_command_clears_pending(client: TestClient) -> None:
    assert send(client, "/stop")[1]["text"] == "stopped"


def test_serve_kinds_and_show(monkeypatch: pytest.MonkeyPatch, settings: Settings, mg: MediaGuru) -> None:
    assert "app" in serve_mod.KINDS
    opened: list[str] = []

    class FakeServer:
        def run(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(serve_mod, "make_server", lambda *_a, **_k: (FakeServer(), lambda: None))
    s = dataclasses.replace(settings, host="0.0.0.0", port=8123)  # noqa: S104
    serve_mod.serve("app", s, show=True, opener=lambda url: opened.append(url) or True)
    serve_mod.serve("app", s, opener=opened.append)
    assert opened == ["http://localhost:8123/"]
    assert serve_mod.browse_url(dataclasses.replace(s, host="::1")) == "http://[::1]:8123/"
    assert serve_mod.browse_url(dataclasses.replace(s, host="127.0.0.1")) == "http://127.0.0.1:8123/"


def test_waitress_round_trip(mg: MediaGuru) -> None:
    import threading  # noqa: PLC0415

    server, close = serve_mod.make_server("app", mg.settings, mg=mg, port=0)
    port = server.effective_port
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/", headers={"host": "localhost"})
        assert r.status_code == 200
        assert "mediaguru chat" in r.text
    finally:
        close()
