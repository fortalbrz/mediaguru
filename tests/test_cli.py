"""CLI tests: MediaGuru, Scheduler, markup and the server are faked; nothing touches the network."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import types
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import Settings
from mediaguru.drafting import Draft
from mediaguru.errors import AuthError, ConfigError, ValidationError
from mediaguru.models import PostResult, Report
from mediaguru.pipelines.publishing import PostImage

runner = CliRunner()


class FakeHistory:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = [
            {"at": 1.0, "text": "hello", "platform": "x", "ok": True, "id": "1"},
            {"at": 2.0, "text": "bad", "platform": "linkedin", "ok": False, "id": None},
        ]

    def recent(self, n: int) -> list[dict[str, Any]]:
        return self.entries[:n]


class FakeMG:
    """Records calls; behaviour is steered by class attributes."""

    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    fail: set[str] = set()
    raise_exc: Exception | None = None
    problems: list[str] = []

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.history = FakeHistory()

    def platform(self, name: str) -> Any:
        return types.SimpleNamespace(validate=lambda _post: list(FakeMG.problems))

    def build_post(self, text: str, media: Any = None) -> str:
        return text

    def post(self, text: str, media: Any = None, **kw: Any) -> Report:
        FakeMG.calls.append(("post", (text, media), kw))
        if FakeMG.raise_exc:
            raise FakeMG.raise_exc
        return Report(tuple(self._result(p, dry_run=kw.get("dry_run", False)) for p in kw["to"]))

    def _result(self, p: str, *, dry_run: bool) -> PostResult:
        if p in FakeMG.fail:
            return PostResult(p, ok=False, error="boom")
        return PostResult(p, ok=True, id=f"{p}-1", url=f"https://{p}/1", dry_run=dry_run)

    def thread(self, text: str, **kw: Any) -> list[Report]:
        FakeMG.calls.append(("thread", (text,), kw))
        return [Report((self._result("x", dry_run=False),)), Report((self._result("x", dry_run=False),))]

    def delete(self, platform: str, post_id: str) -> PostResult:
        FakeMG.calls.append(("delete", (platform, post_id), {}))
        return self._result(platform, dry_run=False)

    def status(self) -> dict[str, dict[str, object]]:
        return {
            "x": {"credentials": True, "authorized": True, "account": {"id": "1", "name": "Me"}, "error": None},
            "linkedin": {"credentials": False, "authorized": False, "account": None, "error": "set env"},
        }


@dataclass(frozen=True)
class FakeJob:
    id: str = "j1"
    at: float = 1_800_000_000.0
    text: str = "later"
    media: tuple[str, ...] = ()
    alt: str | None = None
    platforms: tuple[str, ...] = ("x",)
    status: str = "pending"
    result: dict[str, Any] | None = None


class FakeScheduler:
    cancel_ok = True
    done_status = "done"
    added: list[dict[str, Any]] = []

    def __init__(self, mg: Any) -> None:
        self.mg = mg

    def add(self, text: str, **kw: Any) -> FakeJob:
        FakeScheduler.added.append({"text": text, **kw})
        return FakeJob()

    def jobs(self, status: str | None = None) -> list[FakeJob]:
        return [FakeJob()]

    def cancel(self, job_id: str) -> bool:
        return FakeScheduler.cancel_ok

    async def run_once(self) -> list[FakeJob]:
        return [FakeJob(status=FakeScheduler.done_status)]

    async def run_forever(self, interval: float = 30.0) -> None:
        raise KeyboardInterrupt


class NoLLM:
    """A chat factory that is always "down" and counts how many times the fit step asked for a chat.

    The stubbed X length in ``fakes`` makes every X draft over its limit, so saving a post (``_save_for_later``) tries
    to fit each X draft once, fails to get a chat and saves the draft as it was: the tests that save assert the count.
    """

    asked = 0

    def __call__(self, _settings: object) -> Any:
        NoLLM.asked += 1
        raise ConfigError("no LLM in this test")


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    FakeMG.calls = []
    FakeMG.fail = set()
    FakeMG.raise_exc = None
    FakeMG.problems = []
    FakeScheduler.cancel_ok = True
    FakeScheduler.done_status = "done"
    FakeScheduler.added = []
    monkeypatch.setattr(cli, "MediaGuru", FakeMG)
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.chdir(tmp_path)
    markup = types.ModuleType("mediaguru.markup")
    markup.format_text = lambda text, *, platform: f"[{platform}]{text}"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.markup", markup)
    sched = types.ModuleType("mediaguru.scheduler")
    sched.Scheduler = FakeScheduler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.scheduler", sched)
    xmod = types.ModuleType("mediaguru.platforms.x")
    xmod.x_weighted_length = lambda text: len(text) + 1000  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.platforms.x", xmod)
    NoLLM.asked = 0
    monkeypatch.setattr("mediaguru.drafting.default_chat", NoLLM())  # never the real LLM: a fit attempt is counted


def run(*args: str) -> Any:
    return runner.invoke(cli.app, list(args))


def test_post_markdown_per_platform_and_preflight() -> None:
    res = run("post", "hi")
    assert res.exit_code == 0
    texts = [(c[1][0], c[2]["to"], c[2]["dry_run"]) for c in FakeMG.calls]
    assert texts == [
        ("[x]hi", ["x"], True),
        ("[linkedin]hi", ["linkedin"], True),
        ("[x]hi", ["x"], False),
        ("[linkedin]hi", ["linkedin"], False),
    ]
    assert "x-1" in res.output


def test_post_plain_groups_platforms_and_json() -> None:
    res = run("--json", "post", "hi", "--plain", "--to", "x", "--to", "linkedin", "--alt", "a", "-m", "p.png")
    assert res.exit_code == 0
    assert json.loads(res.output)["ok"] is True
    assert len(FakeMG.calls) == 2
    assert FakeMG.calls[0][2]["to"] == ["x", "linkedin"]
    assert FakeMG.calls[0][2]["alt"] == "a"


def test_post_failure_exit_1() -> None:
    FakeMG.fail = {"linkedin"}
    res = run("post", "hi", "--plain")
    assert res.exit_code == 1
    assert "boom" in res.output


def test_post_dry_run_only_validates() -> None:
    res = run("post", "hi", "--plain", "--dry-run")
    assert res.exit_code == 0
    assert "dry-run" in res.output


def test_post_from_file(tmp_path: Path) -> None:
    f = tmp_path / "t.txt"
    f.write_text("from file", encoding="utf-8")
    assert run("post", "--file", str(f), "--plain", "--to", "x").exit_code == 0
    assert FakeMG.calls[0][1][0] == "from file"


@pytest.mark.parametrize("args", [["post"], ["post", "a", "--file", "x.txt"], ["post", "--file", "missing.txt"]])
def test_post_bad_text_args(args: list[str]) -> None:
    res = run(*args)
    assert res.exit_code == 2
    assert "error:" in res.output
    assert "Traceback" not in res.output


def test_post_unknown_platform() -> None:
    assert run("post", "hi", "--to", "myspace").exit_code == 2


def test_post_validation_error_is_clean() -> None:
    FakeMG.raise_exc = ValidationError("X: too long")
    res = run("post", "hi")
    assert res.exit_code == 2
    assert "X: too long" in res.output
    assert len(FakeMG.calls) == 1  # preflight failed, nothing else was attempted


def test_post_auth_error() -> None:
    FakeMG.raise_exc = AuthError("x is not authorized")
    assert run("post", "hi").exit_code == 2


def test_thread() -> None:
    res = run("thread", "long text")
    assert res.exit_code == 0
    assert FakeMG.calls[0][1] == ("[x]long text",)
    assert FakeMG.calls[0][2] == {"to": ["x"], "limit": 280, "dry_run": False}
    assert "post 2/2" in res.output


def test_thread_json_and_failure() -> None:
    FakeMG.fail = {"x"}
    res = run("--json", "thread", "t", "--plain", "--limit", "100")
    assert res.exit_code == 1
    assert len(json.loads(res.output)["posts"]) == 2


def test_preview_ok_and_json() -> None:
    res = run("preview", "hello", "--to", "x")
    assert res.exit_code == 0
    assert "1008/280" in res.output
    data = json.loads(run("--json", "preview", "hello", "--plain").output)
    assert [d["platform"] for d in data] == ["x", "linkedin"]
    assert data[1]["length"] == 5


def test_preview_problems_exit_2() -> None:
    FakeMG.problems = ["too long"]
    res = run("preview", "hello")
    assert res.exit_code == 2
    assert "problem: too long" in res.output


def test_status_table_and_json() -> None:
    res = run("status")
    assert res.exit_code == 0
    assert "Me" in res.output
    assert "set env" in res.output
    assert json.loads(run("--json", "status").output)["x"]["authorized"] is True


def test_delete() -> None:
    assert run("delete", "x", "123").exit_code == 0
    assert FakeMG.calls[0] == ("delete", ("x", "123"), {})
    FakeMG.fail = {"x"}
    assert run("--json", "delete", "x", "123").exit_code == 1
    assert run("delete", "tiktok", "1").exit_code == 2


def test_history() -> None:
    res = run("history", "-n", "1")
    assert res.exit_code == 0
    assert "hello" in res.output
    assert "bad" not in res.output
    assert len(json.loads(run("--json", "history").output)) == 2


def test_schedule_add_list_cancel() -> None:
    res = run("schedule", "add", "later", "--at", "2026-12-25 09:00", "--to", "x", "-m", "a.png", "--alt", "z")
    assert res.exit_code == 0
    added = FakeScheduler.added[0]
    assert added["media"] == ("a.png",)
    assert added["platforms"] == ("x",)
    assert added["at"].year == 2026
    assert added["at"].tzinfo is not None
    added_json = run("--json", "schedule", "add", "t", "--at", "2026-12-25T09:00", "--plain")
    assert json.loads(added_json.output)["id"] == "j1"
    assert "j1" in run("schedule", "list").output
    assert json.loads(run("--json", "schedule", "list").output)[0]["id"] == "j1"
    assert run("schedule", "cancel", "j1").exit_code == 0
    FakeScheduler.cancel_ok = False
    assert run("schedule", "cancel", "nope").exit_code == 1


def test_schedule_add_markdown_per_platform_and_plain() -> None:
    res = run("schedule", "add", "**b**", "--at", "2026-12-25 09:00")
    assert res.exit_code == 0
    assert [(a["text"], a["platforms"]) for a in FakeScheduler.added] == [
        ("[x]**b**", ("x",)),
        ("[linkedin]**b**", ("linkedin",)),
    ]
    FakeScheduler.added.clear()
    assert run("schedule", "add", "**b**", "--at", "2026-12-25 09:00", "--plain").exit_code == 0
    assert [(a["text"], a["platforms"]) for a in FakeScheduler.added] == [("**b**", ("x", "linkedin"))]
    assert run("schedule", "add", "t", "--at", "2026-12-25 09:00", "--to", "myspace").exit_code == 2


def test_schedule_add_json_many_jobs_is_a_list() -> None:
    data = json.loads(run("--json", "schedule", "add", "t", "--at", "2026-12-25 09:00").output)
    assert isinstance(data, list)
    assert len(data) == 2


def test_preview_x_shows_weighted_length() -> None:
    res = run("preview", "hello", "--to", "x", "--plain")
    assert "1005/280 weighted" in res.output
    assert "weighted" not in run("preview", "hello", "--to", "linkedin", "--plain").output


def test_root_options_only_before_subcommand() -> None:
    assert run("post", "hi", "--plain", "--json").exit_code == 2
    assert run("status", "--config", "x.toml").exit_code == 2


def test_schedule_add_bad_date() -> None:
    res = run("schedule", "add", "t", "--at", "tomorrow-ish")
    assert res.exit_code == 2
    assert "cannot parse" in res.output


def test_schedule_run_once_and_forever() -> None:
    assert run("schedule", "run", "--once").exit_code == 0
    assert json.loads(run("--json", "schedule", "run", "--once").output)[0]["status"] == "done"
    FakeScheduler.done_status = "failed"
    assert run("schedule", "run", "--once").exit_code == 1
    res = run("schedule", "run", "--interval", "1")
    assert res.exit_code == 0
    assert "stopped" in res.output


def test_serve_lazy_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_serve(kind: str, settings: Settings, *, mg: Any, show: bool = False) -> None:
        seen.update(kind=kind, host=settings.host, port=settings.port, mg=mg, show=show)

    mod = types.ModuleType("mediaguru.server.serve")
    mod.serve = fake_serve  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.server.serve", mod)
    monkeypatch.setitem(sys.modules, "mediaguru.server", types.ModuleType("mediaguru.server"))
    assert run("serve", "mcp", "--host", "0.0.0.0", "--port", "9000").exit_code == 0
    assert (seen["kind"], seen["host"], seen["port"]) == ("mcp", "0.0.0.0", 9000)
    assert isinstance(seen["mg"], FakeMG)
    assert seen["show"] is False
    assert run("serve", "app", "--show").exit_code == 0
    assert (seen["kind"], seen["show"]) == ("app", True)
    assert run("serve", "ftp").exit_code == 2


def test_serve_config_error_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise ConfigError("pip install mediaguru[api]")

    mod = types.ModuleType("mediaguru.server.serve")
    mod.serve = boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.server.serve", mod)
    monkeypatch.setitem(sys.modules, "mediaguru.server", types.ModuleType("mediaguru.server"))
    res = run("serve", "api")
    assert res.exit_code == 2
    assert "mediaguru[api]" in res.output


def test_config_show_has_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("X_CLIENT_SECRET", "super-secret-value")
    monkeypatch.setenv("X_CLIENT_ID", "id-value")
    res = run("config", "show")
    assert res.exit_code == 0
    assert "super-secret-value" not in res.output
    assert "http://127.0.0.1:8083/x/auth" in res.output.replace("\n", "")
    data = json.loads(run("--json", "config", "show").output)
    assert data["env"]["X_CLIENT_SECRET"] is True
    assert data["env"]["LINKEDIN_CLIENT_ID"] is False
    assert "super-secret-value" not in json.dumps(data)


def test_config_show_has_versions_and_llm_choice() -> None:
    import pyllmrouter  # noqa: PLC0415

    data = json.loads(run("--json", "config", "show").output)
    assert data["mediaguru"] == cli.__version__
    assert data["pyllmrouter"] == pyllmrouter.__version__
    assert {"llm_provider", "llm_model", "image_provider", "image_model"} <= data.keys()
    text = run("config", "show").output
    for key in ("mediaguru", "pyllmrouter", "llm_provider", "llm_model", "image_provider", "image_model"):
        assert key in text


def test_config_init_defaults_to_config_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert run("config", "init").exit_code == 0
    assert (tmp_path / "config.toml").is_file()
    assert not (tmp_path / "mediaguru.toml").exists()


def test_config_init_refuses_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "out.toml"
    assert run("config", "init", "--path", str(target)).exit_code == 0
    assert Settings.load(target).port == 8083  # the embedded example parses
    assert run("config", "init", "--path", str(target)).exit_code == 2
    assert run("config", "init", "--path", str(tmp_path / "no" / "dir" / "c.toml")).exit_code == 2


def test_config_option_and_bad_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("platforms = [", encoding="utf-8")
    res = run("--config", str(bad), "config", "show")
    assert res.exit_code == 2
    assert "cannot read config" in res.output


def test_auth_prints_redirect_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_auth(mg: Any, platform: str, *, open_browser: bool = True, on_url: Any = None) -> None:
        await asyncio.sleep(0)
        seen.update(platform=platform, open_browser=open_browser)
        on_url("https://auth.example/authorize?x=1")

    monkeypatch.setattr("mediaguru.oauth.run_local_auth", fake_auth)
    res = run("auth", "x", "--no-browser")
    assert res.exit_code == 0
    assert seen == {"platform": "x", "open_browser": False}
    flat = res.output.replace("\n", "")
    assert "http://127.0.0.1:8083/x/auth" in flat
    assert "https://auth.example/authorize?x=1" in flat


def test_auth_prints_ssh_tunnel_hint_for_the_callback_port(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_auth(mg: Any, platform: str, *, open_browser: bool = True, on_url: Any = None) -> None:
        await asyncio.sleep(0)
        on_url("https://auth.example/authorize?x=1")

    monkeypatch.setattr("mediaguru.oauth.run_local_auth", fake_auth)
    flat = run("auth", "x", "--no-browser").output.replace("\n", "")
    assert "ssh -L 8083:127.0.0.1:8083" in flat
    monkeypatch.setenv("X_AUTHORIZED_REDIRECT_URL", "http://localhost:9000/x/auth")
    flat = run("auth", "x", "--no-browser").output.replace("\n", "")
    assert "ssh -L 9000:127.0.0.1:9000" in flat


def test_auth_without_on_url_support(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_auth(mg: Any, platform: str, *, open_browser: bool = True) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr("mediaguru.oauth.run_local_auth", fake_auth)
    res = run("auth", "linkedin")
    assert res.exit_code == 0
    assert "http://127.0.0.1:8083/linkedin/auth" in res.output.replace("\n", "")


def test_auth_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def denied(*_a: Any, **_k: Any) -> None:
        await asyncio.sleep(0)
        raise AuthError("user denied access")

    monkeypatch.setattr("mediaguru.oauth.run_local_auth", denied)
    res = run("auth", "x")
    assert res.exit_code == 2
    assert "user denied access" in res.output
    assert run("auth", "myspace").exit_code == 2


def test_no_args_shows_help() -> None:
    res = runner.invoke(cli.app, [])
    assert "post" in res.output


def test_main_renders_library_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mediaguru import __main__ as entry

    def boom() -> None:
        raise ConfigError("bad cfg")

    monkeypatch.setattr(entry, "app", boom)
    with pytest.raises(SystemExit) as info:
        entry.main()
    assert info.value.code == 2
    assert "bad cfg" in capsys.readouterr().err


# -- chat ------------------------------------------------------------------------------------------------------


def _drafts(*, bad: bool = False) -> list[Draft]:
    probs = ("too long",) if bad else ()
    return [
        Draft("linkedin", "pt-BR", "li pt", 5, 3000),
        Draft("x", "pt-BR", "x pt", 4, 280, probs),
        Draft("linkedin", "en-US", "li en", 5, 3000),
        Draft("x", "en-US", "x en", 4, 280),
    ]


class FakeSession:
    """Stands in for ``DraftSession``: returns the scripted drafts (or raises) and records instructions."""

    instructions: list[str] = []
    result: list[Draft] = []
    raise_exc: Exception | None = None
    image_prompt: str | None = None

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.image_prompt = FakeSession.image_prompt

    async def adraft(self, instruction: str, *, thread: bool = False) -> list[Draft]:
        FakeSession.instructions.append(instruction)
        if FakeSession.raise_exc:
            raise FakeSession.raise_exc
        return FakeSession.result


@pytest.fixture(autouse=True)
def fake_session(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSession.instructions = []
    FakeSession.result = _drafts()
    FakeSession.raise_exc = None
    FakeSession.image_prompt = None
    monkeypatch.setattr(cli, "DraftSession", FakeSession)


def chat_posts() -> list[tuple[str, str]]:
    return [(c[1][0], c[2]["to"][0]) for c in FakeMG.calls if c[0] == "post"]


def test_chat_shows_drafts_with_counts() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write create a post\n/quit\n")
    assert res.exit_code == 0
    assert FakeSession.instructions == ["create a post"]
    for needle in ("li pt", "x en", "pt-BR", "5/3000", "4/280"):
        assert needle in res.output


def test_chat_post_publishes_every_draft_per_platform() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/post\ny\n/quit\n")
    assert res.exit_code == 0
    assert "4 posts" in res.output
    assert chat_posts() == [("li pt", "linkedin"), ("x pt", "x"), ("li en", "linkedin"), ("x en", "x")]
    assert all(c[2]["dry_run"] is False for c in FakeMG.calls)


def test_chat_post_declined_sends_nothing() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/post\nn\n/quit\n")
    assert res.exit_code == 0
    assert chat_posts() == []


def test_chat_yes_flag_skips_confirmation() -> None:
    runner.invoke(cli.app, ["chat", "--yes"], input="/write risk\n/post\n/quit\n")
    assert len(chat_posts()) == 4


def test_chat_post_filters() -> None:
    runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post x pt-BR\n/post LinkedIn en-us\n/quit\n")
    assert chat_posts() == [("x pt", "x"), ("li en", "linkedin")]


def test_chat_post_filter_matching_nothing_sends_nothing() -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post es-ES\n/quit\n")
    assert res.exit_code == 0
    assert chat_posts() == []
    assert "no draft matches" in res.output


def test_chat_post_before_any_draft() -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/post\n/quit\n")
    assert chat_posts() == []
    assert "nothing drafted" in res.output


def test_schedule_args_today_when_still_ahead() -> None:
    now = datetime(2026, 12, 11, 10, 0)
    assert cli._schedule_args(["x", "pt-BR", "14:30"], now) == (["x", "pt-BR"], datetime(2026, 12, 11, 14, 30))


@pytest.mark.parametrize("hhmm", ["10:00", "09:59"])
def test_schedule_args_tomorrow_when_not_ahead(hhmm: str) -> None:
    now = datetime(2026, 12, 11, 10, 0)
    got = cli._schedule_args([hhmm], now)
    assert got is not None
    assert got[1].date() == datetime(2026, 12, 12).date()


@pytest.mark.parametrize("tokens", [[], ["x"], ["24:00"], ["12:60"], ["1430"], ["x", "14:30", "pt"], ["١٤:٣٠"]])
def test_schedule_args_invalid(tokens: list[str]) -> None:
    assert cli._schedule_args(tokens, datetime(2026, 12, 11, 10, 0)) is None


def _pending(tmp_path: Path) -> list[Any]:
    """The posts saved for later under ``<data_dir>/scheduled`` (the tests' data dir is ``tmp_path``)."""
    from mediaguru.scheduled_posts import ScheduledStore

    return ScheduledStore(tmp_path).pending()


def test_chat_schedule_saves_the_selection_and_sends_nothing(tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/schedule x pt-BR 23:59\n/quit\n")
    assert res.exit_code == 0, res.output
    assert chat_posts() == []
    [post] = _pending(tmp_path)
    assert [(d.platform, d.language, d.text) for d in post.drafts] == [("x", "pt-BR", "x pt")]
    assert post.subject == "risk"
    assert (post.when.hour, post.when.minute) == (23, 59)
    assert f"saved for {post.when:%Y-%m-%d %H:%M}: risk" in res.output
    assert "mediaguru run_scheduler must be running to publish it" in " ".join(res.output.split())
    assert "Publish" not in res.output  # saving is not publishing: nothing to confirm
    assert NoLLM.asked == 1


def test_chat_schedule_attaches_the_chat_image(tmp_path: Path) -> None:
    pic = tmp_path / "pic.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n")
    res = runner.invoke(cli.app, ["chat"], input=f"/write risk\n/image {pic}\n/schedule 23:59\n/quit\n")
    assert res.exit_code == 0, res.output
    [post] = _pending(tmp_path)
    assert post.has_image
    assert post.alt is None
    assert len(post.drafts) == 4
    assert NoLLM.asked == 2


def test_chat_schedule_before_any_draft_or_with_no_match_saves_nothing(tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/schedule 23:59\n/write risk\n/schedule es-ES 23:59\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "nothing drafted" in res.output
    assert "no draft matches" in res.output
    assert _pending(tmp_path) == []


def test_chat_schedule_refuses_flagged_drafts(tmp_path: Path) -> None:
    FakeSession.result = _drafts(bad=True)
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/schedule 23:59\n/quit\n")
    assert "too long" in res.output
    assert _pending(tmp_path) == []


def test_schedule_subject_without_a_write_is_the_start_of_the_first_draft(tmp_path: Path) -> None:
    drafts = [Draft("linkedin", None, "a" * 100, 100, 3000), Draft("x", None, "b", 1, 280)]
    mg = FakeMG(Settings(env={}, data_dir=tmp_path))
    at = datetime(2030, 1, 1, 9, 0)
    assert cli._publish_drafts(mg, drafts, [], dry_run=False, yes=False, image=cli._ChatImage(), at=at) is True  # type: ignore[arg-type]
    [post] = _pending(tmp_path)
    assert post.subject == "a" * 80
    assert post.when == at
    assert NoLLM.asked == 1


def test_schedule_subject_without_a_write_is_the_start_of_the_first_selected_draft(tmp_path: Path) -> None:
    drafts = [Draft("linkedin", None, "a" * 100, 100, 3000), Draft("x", None, "b" * 100, 100, 280)]
    mg = FakeMG(Settings(env={}, data_dir=tmp_path))
    at = datetime(2030, 1, 1, 9, 0)
    assert cli._publish_drafts(mg, drafts, ["x"], dry_run=False, yes=False, image=cli._ChatImage(), at=at) is True  # type: ignore[arg-type]
    [post] = _pending(tmp_path)
    assert post.subject == "b" * 80
    assert NoLLM.asked == 1


def test_chat_schedule_save_failure_is_one_red_line_and_the_chat_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mediaguru.scheduled_posts import ScheduledStore

    def broken(*_a: object, **_k: object) -> None:
        raise PermissionError("disk is read-only")

    monkeypatch.setattr(ScheduledStore, "add", broken)
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/schedule 23:59\n/help\n/quit\n", catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert "cannot save the post: disk is read-only" in res.output
    assert "/post [x|linkedin] [lang ...]" in res.output  # /help answered afterwards
    assert NoLLM.asked == 2


def test_schedule_invalid_time_still_prints_usage(tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/schedule x\n/quit\n")
    assert "usage: /schedule" in res.output
    assert chat_posts() == []
    assert _pending(tmp_path) == []


def test_publish_prompt_hhmm_answer_saves(tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/post x\nn\n09:00\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Schedule 2 posts (0 LinkedIn, 2 X)? [HH:MM]" in res.output
    assert chat_posts() == []
    [post] = _pending(tmp_path)
    assert [d.text for d in post.drafts] == ["x pt", "x en"]
    assert (post.subject, post.when.hour, post.when.minute) == ("risk", 9, 0)
    assert FakeSession.instructions == ["risk"]  # the answers were not taken as instructions
    assert NoLLM.asked == 2


@pytest.mark.parametrize("answer", ["later", "", "25:00"])
def test_publish_prompt_non_time_answer_saves_nothing(tmp_path: Path, answer: str) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"/write risk\n/post\nn\n{answer}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert chat_posts() == []
    assert _pending(tmp_path) == []
    assert "saved for" not in res.output


def test_chat_dry_validates_only() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/dry\n/quit\n")
    assert res.exit_code == 0
    assert len(chat_posts()) == 4
    assert all(c[2]["dry_run"] is True for c in FakeMG.calls)


def test_chat_refuses_flagged_drafts() -> None:
    FakeSession.result = _drafts(bad=True)
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post\n/quit\n")
    assert chat_posts() == []
    assert "too long" in res.output


def test_chat_one_failure_does_not_stop_others() -> None:
    FakeMG.fail = {"x"}
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post\n/quit\n")
    assert len(chat_posts()) == 4
    assert res.exit_code == 1
    assert "boom" in res.output


def test_chat_error_in_a_turn_keeps_the_loop() -> None:
    FakeSession.raise_exc = ValidationError("model reply is missing the X post")
    res = runner.invoke(cli.app, ["chat"], input="/write risk\n/help\n/nope\n/quit\n")
    assert res.exit_code == 0
    assert "missing the X post" in res.output
    assert "/post [x|linkedin] [lang ...]" in res.output
    assert "unknown command" in res.output


def test_chat_eof_exits_cleanly() -> None:
    assert runner.invoke(cli.app, ["chat"], input="").exit_code == 0


def test_select_helper() -> None:
    d = _drafts()
    assert cli._select(d, []) == d
    assert [x.text for x in cli._select(d, ["x"])] == ["x pt", "x en"]
    assert [x.text for x in cli._select(d, ["PT-br", "linkedin"])] == ["li pt"]
    assert cli._select(d, ["fr-FR"]) == []


# -- images ----------------------------------------------------------------------------------------------------


@pytest.fixture
def gen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Stub image generation (prompts recorded); ``boom`` fails like an unavailable provider."""
    from mediaguru import images

    prompts: list[str] = []

    async def fake(settings: Settings, prompt: str, *, directory: Path | None = None) -> images.GeneratedFile:  # ruff: ignore[unused-async]
        prompts.append(prompt)
        if prompt == "boom":
            raise ConfigError("image generation failed: no provider")
        path = tmp_path / "generated.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        return images.GeneratedFile(path, "gemini", "m1", prompt)

    monkeypatch.setattr(images, "agenerate_image", fake)
    return prompts


def posts_with_media() -> list[tuple[Any, dict[str, Any]]]:
    return [(c[1][1], c[2]) for c in FakeMG.calls if c[0] == "post"]


def test_post_generate_image_attaches_it(gen: list[str], tmp_path: Path) -> None:
    res = run("post", "hi", "--generate-image", "a lighthouse", "--to", "x")
    assert res.exit_code == 0, res.output
    assert gen == ["a lighthouse"]
    media, kw = posts_with_media()[-1]
    assert media == [tmp_path / "generated.png"]
    assert kw["alt"] == "a lighthouse"


def test_post_generate_image_keeps_explicit_alt(gen: list[str]) -> None:
    run("post", "hi", "-g", "a lighthouse", "--alt", "mine", "--to", "x")
    assert posts_with_media()[-1][1]["alt"] == "mine"


def test_post_generate_and_media_are_exclusive(gen: list[str], tmp_path: Path) -> None:
    pic = tmp_path / "a.png"
    pic.write_bytes(b"x")
    res = run("post", "hi", "-m", str(pic), "-g", "p")
    assert res.exit_code == 2
    assert "either" in res.output
    assert gen == []
    assert FakeMG.calls == []


def test_post_generation_failure_sends_nothing(gen: list[str]) -> None:
    res = run("post", "hi", "-g", "boom")
    assert res.exit_code == 2
    assert "image generation failed" in res.output
    assert FakeMG.calls == []


def test_post_dry_run_does_not_generate(gen: list[str]) -> None:
    assert run("post", "hi", "-g", "p", "--dry-run").exit_code == 0
    assert gen == []


def test_chat_image_generate_then_post_attaches_to_every_post(gen: list[str], tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/image gen a red lighthouse\n/post\n/quit\n")
    assert res.exit_code == 0, res.output
    assert gen == ["a red lighthouse"]
    assert len(chat_posts()) == 4
    assert all(m == [tmp_path / "generated.png"] for m, _ in posts_with_media())
    assert all(kw["alt"] == "a red lighthouse" for _, kw in posts_with_media())


def test_chat_image_gen_without_prompt_uses_the_last_instruction(gen: list[str]) -> None:
    runner.invoke(cli.app, ["chat"], input="/write market risk\n/image gen\n/quit\n")
    assert "market risk" in gen[0]


def test_chat_image_gen_prefers_the_llm_image_prompt(gen: list[str]) -> None:
    FakeSession.image_prompt = "llm written prompt"
    runner.invoke(cli.app, ["chat"], input="/write market risk\n/image gen\n/quit\n")
    assert gen == ["llm written prompt"]


def test_chat_image_path_and_off(tmp_path: Path) -> None:
    pic = tmp_path / "my pic.png"
    pic.write_bytes(b"\x89PNG")
    res = runner.invoke(
        cli.app,
        ["chat", "-y"],
        input=f"/write risk\n/image {pic}\n/image\n/post x pt-BR\n/image off\n/post x en-US\n/quit\n",
    )
    assert res.exit_code == 0, res.output
    first, second = posts_with_media()
    assert first[0] == [pic]
    assert second[0] is None
    assert "my pic.png" in res.output


def test_chat_image_path_must_exist() -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/image nope.png\n/post x pt-BR\n/quit\n")
    assert "not a file" in res.output
    assert posts_with_media()[0][0] is None


def test_chat_image_generation_failure_keeps_the_loop(gen: list[str]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/image gen boom\n/post x pt-BR\n/quit\n")
    assert res.exit_code == 0
    assert "image generation failed" in res.output
    assert posts_with_media()[0][0] is None


def test_chat_auto_generates_when_image_is_enabled(gen: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSession.image_prompt = "auto prompt"
    monkeypatch.setattr(cli, "_settings", lambda _ctx: Settings(env={}, create_image=True))
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post x pt-BR\n/quit\n")
    assert gen == ["auto prompt"]
    assert posts_with_media()[0][0] is not None
    assert "generated image" in res.output


def test_chat_auto_generation_failure_is_only_a_warning(gen: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSession.image_prompt = "boom"
    monkeypatch.setattr(cli, "_settings", lambda _ctx: Settings(env={}, create_image=True))
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/post x pt-BR\n/quit\n")
    assert res.exit_code == 0
    assert "image generation failed" in res.output
    assert posts_with_media()[0][0] is None


# -- version / status ------------------------------------------------------------------------------------------

LLM_INFO = {
    "pyllmrouter": "0.4.5",
    "provider": "ollama (auto)",
    "model": "qwen3:8b",
    "image_provider": "gemini",
    "image_model": "gemini-2.5-flash-image",
}


@pytest.fixture(autouse=True)
def fake_llm_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """``status`` must not probe real providers in unit tests."""
    monkeypatch.setattr(cli, "llm_info", lambda _settings: dict(LLM_INFO))


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_prints_the_pyproject_version(flag: str) -> None:
    import tomllib

    expected = tomllib.loads(Path(cli.__file__).parents[2].joinpath("pyproject.toml").read_text(encoding="utf-8"))
    res = run(flag)
    assert res.exit_code == 0
    assert res.output.strip() == f"mediaguru {expected['project']['version']}"
    assert FakeMG.calls == []


def test_status_shows_versions_and_llm_selection() -> None:
    res = run("status")
    assert res.exit_code == 0
    for needle in ("mediaguru", "pyllmrouter", "0.4.5", "ollama (auto)", "qwen3:8b", "gemini-2.5-flash-image"):
        assert needle in res.output
    assert "image provider" in res.output
    assert "image model" in res.output


def test_status_json_has_versions_and_llm() -> None:
    data = json.loads(run("--json", "status").output)
    assert data["x"]["authorized"] is True  # platforms stay at the top level
    assert data["mediaguru"] == cli.__version__
    assert data["llm"] == LLM_INFO


def test_status_without_pyllmrouter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "llm_info", lambda _settings: {"pyllmrouter": None})
    res = run("status")
    assert res.exit_code == 0
    assert "not installed" in res.output


def thread_drafts() -> list[Draft]:
    return [
        Draft("linkedin", None, "li", 2, 3000),
        Draft("x", None, "t1\n---\nt2", 2, 280, parts=("t1", "t2")),
    ]


def test_chat_thread_toggle_is_passed_to_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def adraft(  # ruff: ignore[unused-async]
        self: FakeSession, instruction: str, *, thread: bool = False
    ) -> list[Draft]:
        seen.append(thread)
        return FakeSession.result

    monkeypatch.setattr(FakeSession, "adraft", adraft)
    res = runner.invoke(
        cli.app, ["chat"], input="/write a\n/thread\n/write b\n/thread off\n/write c\n/thread on\n/write d\n/quit\n"
    )
    assert res.exit_code == 0, res.output
    assert seen == [False, True, False, True]
    assert "a thread" in res.output
    assert "a single post" in res.output


def test_chat_shows_and_publishes_a_thread_as_a_reply_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSession.result = thread_drafts()
    sent: list[tuple[str, ...]] = []

    class Mg:
        settings = Settings(env={})

        def post(self, text: str, media: object = None, **kw: object) -> Report:
            return Report((PostResult("linkedin", ok=True, url="u"),))

        def post_thread(self, parts: tuple[str, ...], **kw: object) -> list[Report]:
            sent.append(tuple(parts))
            return [Report((PostResult("x", ok=True, url=f"u{i}"),)) for i, _ in enumerate(parts)]

    monkeypatch.setattr(cli, "_mg", lambda _ctx: Mg())
    res = runner.invoke(cli.app, ["chat", "-y"], input="/write risk\n/thread on\n/post\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "THREAD" in res.output
    assert sent == [("t1", "t2")]


# -- /arxiv ----------------------------------------------------------------------------------------------------


class FakeArxiv:
    """Stands in for ``ArxivResumePost``: scripted preparation and publication."""

    instances: list[FakeArxiv] = []
    error: Exception | None = None
    fail = False

    def __init__(self, mg: object) -> None:
        self.blacklist = type("B", (), {"path": Path("bl.json")})()
        self.dry_run: bool | None = None
        FakeArxiv.instances.append(self)

    links: ClassVar[list[str | None]] = []
    already = False

    async def prepare(self, link: str | None = None) -> object:
        from mediaguru.pipelines.arxiv import Article, ArxivRun

        FakeArxiv.links.append(link)
        if FakeArxiv.error:
            raise FakeArxiv.error
        article = Article("2612.00001", "Alpha signals", "abs", ("Ada",), "2026-12-01", ("q-fin.TR",))
        return ArxivRun(
            article, "why it matters", Path("a.pdf"), "the summary", _drafts(), already_posted=FakeArxiv.already
        )

    async def publish(
        self, run: object, *, dry_run: bool = False, confirm: Callable[..., bool] | None = None, image: object = None
    ) -> object:
        import dataclasses as dc

        self.dry_run = dry_run
        if not dry_run and confirm is not None and not confirm(run):
            return run
        ok = not FakeArxiv.fail
        results = [
            (d, [PostResult(d.platform, ok=ok, url="u" if ok else None, error=None if ok else "boom", dry_run=dry_run)])
            for d in run.drafts  # type: ignore[attr-defined]
        ]
        return dc.replace(run, results=results, published=ok and not dry_run)  # type: ignore[type-var]


@pytest.fixture
def fake_arxiv(monkeypatch: pytest.MonkeyPatch) -> type[FakeArxiv]:
    FakeArxiv.instances, FakeArxiv.error, FakeArxiv.fail = [], None, False
    FakeArxiv.links, FakeArxiv.already = [], False
    monkeypatch.setattr("mediaguru.pipelines.arxiv.ArxivResumePost", FakeArxiv)
    return FakeArxiv


def test_chat_arxiv_shows_the_paper_summary_and_drafts_then_publishes(fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/arxiv\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Alpha signals" in res.output
    assert "https://arxiv.org/pdf/2612.00001" in res.output
    assert "the summary" in res.output
    assert "li pt" in res.output
    assert "added to the blacklist" in res.output
    assert fake_arxiv.instances[0].dry_run is False


def test_chat_arxiv_asks_for_confirmation(fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/arxiv\nn\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Publish 4 posts" in res.output
    assert "nothing sent" in res.output
    assert "added to the blacklist" not in res.output


def test_chat_arxiv_confirmed_publishes(fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/arxiv\ny\n/quit\n")
    assert "added to the blacklist" in res.output


def test_chat_arxiv_dry_never_asks_or_blacklists(fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/arxiv dry\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "dry-run" in res.output
    assert "added to the blacklist" not in res.output
    assert fake_arxiv.instances[0].dry_run is True


def test_chat_arxiv_failure_exits_1_without_blacklisting(fake_arxiv: type[FakeArxiv]) -> None:
    fake_arxiv.fail = True
    res = runner.invoke(cli.app, ["chat", "-y"], input="/arxiv\n/quit\n")
    assert res.exit_code == 1
    assert "FAILED" in res.output
    assert "added to the blacklist" not in res.output


def test_chat_arxiv_error_is_one_red_line_and_the_chat_goes_on(fake_arxiv: type[FakeArxiv]) -> None:
    fake_arxiv.error = ValidationError("no new arXiv q-fin paper to post")
    res = runner.invoke(cli.app, ["chat", "-y"], input="/arxiv\n/help\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "no new arXiv q-fin paper" in res.output
    assert "/arxiv" in res.output  # /help still works afterwards


def test_arxiv_has_no_cli_command() -> None:
    assert not any("arxiv" in (c.name or getattr(c.callback, "__name__", "")) for c in cli.app.registered_commands)


# -- /common_topic ---------------------------------------------------------------------------------------------


class FakeCommonTopic:
    """Stands in for ``CommonTopicPost``."""

    topic = "market risk"
    error: Exception | None = None
    fail = False
    seen: ClassVar[list[dict[str, object]]] = []
    images: ClassVar[list[object]] = []

    def __init__(self, mg: object) -> None:
        pass

    def pick(self) -> str:
        if FakeCommonTopic.error:
            raise FakeCommonTopic.error
        return FakeCommonTopic.topic

    async def trending(self, topic: str) -> str:  # ruff: ignore[unused-async]
        return f"hot take on {topic}"

    async def draft(  # ruff: ignore[unused-async]
        self, topic: str, *, thread: bool = False, trend: str | None = None
    ) -> list[Draft]:
        FakeCommonTopic.seen.append({"topic": topic, "thread": thread, "trend": trend})
        return _drafts()

    async def publish(
        self, run: Any, *, dry_run: bool = False, confirm: Callable[..., bool] | None = None, image: object = None
    ) -> Any:
        import dataclasses as dc

        FakeCommonTopic.images.append(image)
        if not dry_run and confirm is not None and not confirm(run):
            return run
        ok = not FakeCommonTopic.fail
        results = [
            (d, [PostResult(d.platform, ok=ok, url="u" if ok else None, error=None if ok else "boom", dry_run=dry_run)])
            for d in run.drafts
        ]
        return dc.replace(run, results=results, published=ok and not dry_run)


@pytest.fixture
def fake_topic(monkeypatch: pytest.MonkeyPatch) -> type[FakeCommonTopic]:
    FakeCommonTopic.error, FakeCommonTopic.fail, FakeCommonTopic.seen = None, False, []
    FakeCommonTopic.images = []
    monkeypatch.setattr("mediaguru.pipelines.common_topic.CommonTopicPost", FakeCommonTopic)
    return FakeCommonTopic


def test_chat_common_topic_shows_topic_and_posts_then_publishes(fake_topic: type[FakeCommonTopic]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "market risk" in res.output
    assert "li pt" in res.output
    assert res.output.count("OK") == 4
    assert fake_topic.seen == [{"topic": "market risk", "thread": False, "trend": None}]


@pytest.mark.parametrize(
    ("image_on", "made", "attached"), [(True, True, True), (True, False, False), (False, True, False)]
)
def test_chat_pipelines_attach_the_image_when_it_is_on_and_go_without_it_when_it_fails(
    fake_topic: type[FakeCommonTopic],
    monkeypatch: pytest.MonkeyPatch,
    *,
    image_on: bool,
    made: bool,
    attached: bool,
) -> None:
    async def fake_image(settings: object, drafts: list[Draft]) -> PostImage | None:
        await asyncio.sleep(0)
        return PostImage(Path("i.png"), "alt") if made else None

    monkeypatch.setattr(cli, "_settings", lambda _ctx: Settings(env={}, create_image=image_on))
    monkeypatch.setattr(cli, "try_make_image", fake_image)
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic\n/common_topic dry\n/quit\n")
    assert res.exit_code == 0, res.output
    assert fake_topic.images == [
        PostImage(Path("i.png"), "alt") if attached else None,
        None,
    ]
    assert res.output.count("OK") == 8  # the posts went out, image or not


def test_chat_common_topic_follows_the_thread_toggle(fake_topic: type[FakeCommonTopic]) -> None:
    runner.invoke(cli.app, ["chat", "-y"], input="/thread on\n/common_topic\n/quit\n")
    assert fake_topic.seen == [{"topic": "market risk", "thread": True, "trend": None}]


def test_chat_common_topic_trend_searches_then_drafts_about_it(fake_topic: type[FakeCommonTopic]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic trend\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "hot take on market risk" in res.output
    assert fake_topic.seen == [{"topic": "market risk", "thread": False, "trend": "hot take on market risk"}]


def test_chat_common_topic_rejects_unknown_arguments(fake_topic: type[FakeCommonTopic]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic hot\n/quit\n")
    assert "usage: /common_topic" in res.output
    assert fake_topic.seen == []


def test_chat_common_topic_confirmation_can_be_declined(fake_topic: type[FakeCommonTopic]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/common_topic\nn\n/quit\n")
    assert "Publish 4 posts" in res.output
    assert "nothing sent" in res.output
    assert "OK" not in res.output


def test_pipeline_confirm_hhmm_saves_with_image(
    fake_topic: type[FakeCommonTopic], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pic = tmp_path / "made.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def fake_image(settings: object, drafts: list[Draft]) -> PostImage | None:
        await asyncio.sleep(0)
        return PostImage(pic, "a chart")

    monkeypatch.setattr(cli, "_settings", lambda _ctx: Settings(env={}, create_image=True, data_dir=tmp_path))
    monkeypatch.setattr(cli, "try_make_image", fake_image)
    res = runner.invoke(cli.app, ["chat"], input="/common_topic\nn\n09:00\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "OK" not in res.output  # nothing was published
    [post] = _pending(tmp_path)
    assert post.has_image
    assert post.alt == "a chart"
    assert post.subject == "market risk"
    assert len(post.drafts) == 4
    assert (post.when.hour, post.when.minute) == (9, 0)
    assert f"saved for {post.when:%Y-%m-%d %H:%M}: market risk" in res.output
    assert "nothing sent" not in res.output  # it was saved: "saved for" already says what happened
    assert NoLLM.asked == 2


def test_chat_common_topic_dry_never_asks(fake_topic: type[FakeCommonTopic]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/common_topic dry\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "dry-run" in res.output
    assert "Publish 4 posts" not in res.output


def test_chat_common_topic_failure_exits_1(fake_topic: type[FakeCommonTopic]) -> None:
    fake_topic.fail = True
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic\n/quit\n")
    assert res.exit_code == 1
    assert "FAILED" in res.output


def test_chat_common_topic_error_is_one_red_line(fake_topic: type[FakeCommonTopic]) -> None:
    fake_topic.error = ConfigError("no topics to post about")
    res = runner.invoke(cli.app, ["chat", "-y"], input="/common_topic\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "no topics to post about" in res.output


def test_common_topic_has_no_cli_command() -> None:
    assert not any("topic" in (c.name or getattr(c.callback, "__name__", "")) for c in cli.app.registered_commands)


@pytest.mark.parametrize("command", ["/arxiv", "/common_topic"])
def test_chat_pipeline_commands_reject_unknown_arguments(
    command: str, fake_arxiv: type[FakeArxiv], fake_topic: type[FakeCommonTopic]
) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"{command} dry dry\n{command} one two\n/quit\n")
    assert res.exit_code == 0, res.output
    assert res.output.count(f"usage: {command} [dry]") == 2
    assert fake_arxiv.instances == []
    assert fake_topic.seen == []


def test_chat_arxiv_shows_the_blacklist_warning(fake_arxiv: type[FakeArxiv], monkeypatch: pytest.MonkeyPatch) -> None:
    original = FakeArxiv.publish

    async def with_warning(self: FakeArxiv, run: Any, **kw: Any) -> Any:
        import dataclasses as dc

        return dc.replace(await original(self, run, **kw), warning="cannot write the arXiv blacklist")  # type: ignore[type-var]

    monkeypatch.setattr(FakeArxiv, "publish", with_warning)
    res = runner.invoke(cli.app, ["chat", "-y"], input="/arxiv\n/quit\n")
    assert "warning: cannot write the arXiv blacklist" in res.output
    assert "added to the blacklist" not in res.output


PDF_LINK = "https://arxiv.org/pdf/2612.00001"


@pytest.mark.parametrize("line", [f"/arxiv {PDF_LINK}", f"/arxiv dry {PDF_LINK}", f"/arxiv {PDF_LINK} DRY"])
def test_chat_arxiv_accepts_an_optional_link_with_or_without_dry(line: str, fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"{line}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert fake_arxiv.links == [PDF_LINK]
    assert fake_arxiv.instances[0].dry_run is ("dry" in line.lower())


def test_chat_arxiv_without_a_link_searches(fake_arxiv: type[FakeArxiv]) -> None:
    runner.invoke(cli.app, ["chat", "-y"], input="/arxiv\n/quit\n")
    assert fake_arxiv.links == [None]


def test_chat_arxiv_says_when_the_paper_was_already_posted(fake_arxiv: type[FakeArxiv]) -> None:
    fake_arxiv.already = True
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/arxiv {PDF_LINK}\n/quit\n")
    assert "already in the blacklist" in res.output


def test_chat_arxiv_bad_link_is_one_red_line(fake_arxiv: type[FakeArxiv]) -> None:
    fake_arxiv.error = ValidationError("not an arXiv link: 'https://example.com/x.pdf'")
    res = runner.invoke(cli.app, ["chat", "-y"], input="/arxiv https://example.com/x.pdf\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "not an arXiv link" in res.output


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("\\arxiv", "/arxiv"),
        ("\\ARXIV dry", "/ARXIV dry"),
        (f"\\arxiv dry {PDF_LINK}", f"/arxiv dry {PDF_LINK}"),
        ("\\common_topic", "/common_topic"),
        ("\\quit", "/quit"),
        ("/arxiv", "/arxiv"),
        ("\\unknown thing", "\\unknown thing"),
        (r"\\server\share is a path", r"\\server\share is a path"),
        ("write about \\arxiv", "write about \\arxiv"),
    ],
)
def test_backslash_commands_mean_slash_commands(line: str, expected: str) -> None:
    assert cli._normalize_command(line) == expected


def test_chat_accepts_backslash_arxiv(fake_arxiv: type[FakeArxiv]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"\\arxiv {PDF_LINK}\n\\quit\n")
    assert res.exit_code == 0, res.output
    assert fake_arxiv.links == [PDF_LINK]


# -- /resume ---------------------------------------------------------------------------------------------------

X_LINK = "https://x.com/HuggingModels/status/2129668957653410064?s=08"


class FakeResume:
    """Stands in for ``LinkResumePost``: scripted preparation and publication."""

    instances: ClassVar[list[FakeResume]] = []
    seen: ClassVar[list[dict[str, object]]] = []
    error: Exception | None = None
    fail = False

    def __init__(self, mg: object) -> None:
        self.dry_run: bool | None = None
        FakeResume.instances.append(self)

    async def prepare(self, link: str, *, thread: bool = False) -> object:  # ruff: ignore[unused-async]
        from mediaguru.pipelines.link_resume import Document, LinkResumeRun

        FakeResume.seen.append({"link": link, "thread": thread})
        if FakeResume.error:
            raise FakeResume.error
        doc = Document(link, "Quant models", "x" * 120, "X post")
        return LinkResumeRun(doc, "the resume", _drafts())

    async def publish(  # ruff: ignore[unused-async]
        self, run: Any, *, dry_run: bool = False, confirm: Callable[..., bool] | None = None, image: object = None
    ) -> Any:
        import dataclasses as dc

        self.dry_run = dry_run
        if not dry_run and confirm is not None and not confirm(run):
            return run
        ok = not FakeResume.fail
        results = [
            (d, [PostResult(d.platform, ok=ok, url="u" if ok else None, error=None if ok else "boom", dry_run=dry_run)])
            for d in run.drafts
        ]
        return dc.replace(run, results=results, published=ok and not dry_run)


@pytest.fixture
def fake_resume(monkeypatch: pytest.MonkeyPatch) -> type[FakeResume]:
    FakeResume.instances, FakeResume.seen, FakeResume.error, FakeResume.fail = [], [], None, False
    monkeypatch.setattr("mediaguru.pipelines.link_resume.LinkResumePost", FakeResume)
    return FakeResume


@pytest.mark.parametrize(
    ("cmd", "tokens", "expected"),
    [
        ("/resume", [], None),
        ("/resume", ["dry"], None),
        ("/resume", ["URI"], (False, "URI")),
        ("/resume", ["dry", "URI"], (True, "URI")),
        ("/resume", ["URI", "dry"], (True, "URI")),
        ("/resume", ["URI", "DRY"], (True, "URI")),
        ("/resume", ["one", "two"], None),
        ("/resume", ["dry", "dry", "URI"], None),
        ("/resume", ["dry", "dry"], None),
        ("/arxiv", [], (False, None)),
        ("/arxiv", ["dry"], (True, None)),
        ("/arxiv", ["dry", "LINK"], (True, "LINK")),
        ("/arxiv", ["one", "two"], None),
        ("/arxiv", ["dry", "dry"], None),
        ("/common_topic", [], (False, None)),
        ("/common_topic", ["dry"], (True, None)),
        ("/common_topic", ["something"], None),
        ("/common_topic", ["dry", "dry"], None),
    ],
)
def test_pipeline_args(cmd: str, tokens: list[str], expected: tuple[bool, str | None] | None) -> None:
    assert cli._pipeline_args(cmd, tokens) == expected


def test_resume_is_a_chat_word_and_a_help_row() -> None:
    assert "resume" in cli.CHAT_WORDS
    assert any(command.startswith("/resume [dry] URI") for command, _ in cli.CHAT_COMMANDS)
    assert "/resume [dry] URI" in runner.invoke(cli.app, ["chat"], input="/help\n/quit\n").output


def test_backslash_resume_means_slash_resume() -> None:
    assert cli._normalize_command(f"\\resume {X_LINK}") == f"/resume {X_LINK}"
    assert cli._normalize_command("\\resume dry u") == "/resume dry u"


def test_resume_has_no_cli_command() -> None:
    assert not any("resume" in (c.name or getattr(c.callback, "__name__", "")) for c in cli.app.registered_commands)


def test_chat_resume_without_a_uri_prints_the_usage_and_runs_nothing(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/resume\n/resume dry\n/quit\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("usage: /resume [dry] URI") == 2
    assert fake_resume.instances == []
    assert fake_resume.seen == []


def test_chat_resume_rejects_two_uris_or_two_drys(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/resume {X_LINK} {X_LINK}\n/resume dry dry {X_LINK}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("usage: /resume [dry] URI") == 2
    assert fake_resume.instances == []


def test_chat_resume_shows_the_document_summary_and_drafts_then_publishes(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/resume {X_LINK}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Quant models" in res.output
    assert "HuggingModels/status/2129668957653410064" in res.output
    assert "X post, 120 characters" in res.output
    assert "the resume" in res.output
    assert "summary (10 characters)" in res.output
    assert "li pt" in res.output
    assert res.output.count("OK") == 4
    assert fake_resume.seen == [{"link": X_LINK, "thread": False}]
    assert fake_resume.instances[0].dry_run is False


def test_chat_resume_follows_the_thread_toggle(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(
        cli.app, ["chat", "-y"], input=f"/thread on\n/resume {X_LINK}\n/thread off\n/resume {X_LINK}\n/quit\n"
    )
    assert res.exit_code == 0, res.output
    assert [s["thread"] for s in fake_resume.seen] == [True, False]


def test_chat_resume_asks_for_confirmation_and_publishes_when_agreed(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"/resume {X_LINK}\ny\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Publish 4 posts" in res.output
    assert res.output.count("OK") == 4
    assert "nothing sent" not in res.output


def test_chat_resume_confirmation_can_be_declined(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"/resume {X_LINK}\nn\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Publish 4 posts" in res.output
    assert "nothing sent" in res.output
    assert "OK" not in res.output


def test_chat_resume_hhmm_answer_saves_under_the_document_title(fake_resume: type[FakeResume], tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"/resume {X_LINK}\nn\n18:15\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "OK" not in res.output
    [post] = _pending(tmp_path)
    assert (post.subject, post.when.hour, post.when.minute) == ("Quant models", 18, 15)
    assert not post.has_image  # [llm] image is off
    assert "nothing sent" not in res.output
    assert NoLLM.asked == 2


class FakeGithub:
    """Stands in for ``GithubPost``: one scripted repository, publication only after the confirmation."""

    blacklisted: ClassVar[list[str]] = []

    def __init__(self, mg: object) -> None:
        self.blacklist = types.SimpleNamespace(add=lambda repo: FakeGithub.blacklisted.append(repo.full_name))

    async def prepare(self, target: str, *, trend: bool = False, thread: bool = False) -> object:  # ruff: ignore[unused-async]
        from mediaguru.pipelines.github import GithubRun, Repo
        from mediaguru.pipelines.link_resume import Document

        repo = Repo("octo", "tool", stars=3)
        return GithubRun(repo, Document(repo.link, "tool", "readme", "README"), "the summary", _drafts())

    async def publish(  # ruff: ignore[unused-async]
        self, run: Any, *, dry_run: bool = False, confirm: Callable[..., bool] | None = None, image: object = None
    ) -> Any:
        if not dry_run and confirm is not None and not confirm(run):
            return run
        raise AssertionError("nothing is published in these tests")


@pytest.mark.parametrize(("answer", "said"), [("n\n", True), ("n\n10:30\n", False)])
def test_chat_github_says_nothing_sent_only_when_nothing_was_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str, said: bool
) -> None:
    FakeGithub.blacklisted = []
    monkeypatch.setattr("mediaguru.pipelines.github.GithubPost", FakeGithub)
    res = runner.invoke(cli.app, ["chat"], input=f"/github octo/tool\n{answer}/quit\n")
    assert res.exit_code == 0, res.output
    assert ("nothing sent" in res.output) is said
    assert len(_pending(tmp_path)) == (0 if said else 1)
    assert FakeGithub.blacklisted == ([] if said else ["octo/tool"])
    assert NoLLM.asked == (0 if said else 2)


@pytest.mark.parametrize("line", [f"/resume dry {X_LINK}", f"/resume {X_LINK} dry", f"/resume {X_LINK} DRY"])
def test_chat_resume_dry_never_asks(line: str, fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"{line}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "dry-run" in res.output
    assert "Publish 4 posts" not in res.output
    assert fake_resume.seen == [{"link": X_LINK, "thread": False}]
    assert fake_resume.instances[0].dry_run is True


def test_chat_resume_failure_exits_1(fake_resume: type[FakeResume]) -> None:
    fake_resume.fail = True
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/resume {X_LINK}\n/quit\n")
    assert res.exit_code == 1
    assert "FAILED" in res.output
    assert "boom" in res.output


@pytest.mark.parametrize("error", [ValidationError("nothing readable at that link"), ConfigError("no LLM configured")])
def test_chat_resume_error_is_one_red_line_and_the_chat_goes_on(
    error: Exception, fake_resume: type[FakeResume]
) -> None:
    fake_resume.error = error
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/resume {X_LINK}\n/help\n/quit\n")
    assert res.exit_code == 0, res.output
    assert str(error) in res.output
    assert "/resume [dry] URI" in res.output  # /help still works afterwards
    assert "OK" not in res.output


def test_chat_resume_failure_is_remembered_after_later_commands(fake_resume: type[FakeResume]) -> None:
    fake_resume.fail = True
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/resume {X_LINK}\n/help\n/nope\n/quit\n")
    assert res.exit_code == 1


def test_chat_accepts_backslash_resume(fake_resume: type[FakeResume]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"\\resume dry {X_LINK}\n\\quit\n")
    assert res.exit_code == 0, res.output
    assert fake_resume.seen == [{"link": X_LINK, "thread": False}]
    assert fake_resume.instances[0].dry_run is True


# -- /scheduler and `mediaguru scheduler` ----------------------------------------------------------------------


class FakeSchedulerPost:
    """Stands in for ``SchedulerPost`` (the daily-post service, not the ``schedule`` queue): scripted plan and run."""

    instances: ClassVar[list[FakeSchedulerPost]] = []
    plan_items: ClassVar[list[Any]] = []
    plan_error: Exception | None = None
    run_error: BaseException | None = None
    outcome = "ok"  # "ok" (saved; dry run: valid) | "error" | "failed" (dry run: a platform refused) | "warning"
    image = False
    plans: ClassVar[list[int]] = []
    runs: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, mg: object, *, schedule: object = None) -> None:
        self.schedule = schedule
        FakeSchedulerPost.instances.append(self)

    def plan(self, days: int) -> list[Any]:
        FakeSchedulerPost.plans.append(days)
        if FakeSchedulerPost.plan_error:
            raise FakeSchedulerPost.plan_error
        return list(FakeSchedulerPost.plan_items)

    async def arun(  # ruff: ignore[unused-async]
        self,
        days: int,
        *,
        plan: list[Any] | None = None,
        dry_run: bool = False,
        thread: bool = False,
        on_start: Callable[[Any], None] | None = None,
        on_result: Callable[[Any], None] | None = None,
    ) -> Any:
        from datetime import datetime
        from pathlib import Path

        from mediaguru.pipelines.scheduler import ScheduledResult, SchedulerRun
        from mediaguru.scheduled_posts import SavedPost

        FakeSchedulerPost.runs.append({"days": days, "dry_run": dry_run, "thread": thread})
        plan = list(plan) if plan is not None else self.plan(days)
        results: list[Any] = []
        for i, item in enumerate(plan):
            if on_start:
                on_start(item)
            if FakeSchedulerPost.run_error:
                raise FakeSchedulerPost.run_error
            outcome = FakeSchedulerPost.outcome
            warning = "cannot write the arXiv blacklist" if outcome == "warning" else None
            if outcome == "error":
                result = ScheduledResult(item, error="no new arXiv q-fin paper")
            elif dry_run:
                ok = outcome != "failed"
                answers = [
                    (d, [PostResult(d.platform, ok=ok, error=None if ok else "boom", dry_run=True)]) for d in _drafts()
                ]
                result = ScheduledResult(item, results=answers, warning=warning)
            else:
                image = Path(f"img{i}.png") if FakeSchedulerPost.image else None
                saved = SavedPost(
                    f"id{i}", item.when, f"subject of {item.post}", tuple(_drafts()), image, None, datetime(2030, 1, 1)
                )
                result = ScheduledResult(item, saved, warning=warning)
            results.append(result)
            if on_result:
                on_result(result)
        return SchedulerRun(plan, results)


def _plan(*posts: str) -> list[Any]:
    from datetime import datetime

    from mediaguru.pipelines.scheduler import ScheduledPost

    return [ScheduledPost(datetime(2030, 1, 2 + i // 2, 7 + 12 * (i % 2), 0), post) for i, post in enumerate(posts)]


@pytest.fixture
def fake_sched(monkeypatch: pytest.MonkeyPatch) -> type[FakeSchedulerPost]:
    FakeSchedulerPost.instances, FakeSchedulerPost.plans, FakeSchedulerPost.runs = [], [], []
    FakeSchedulerPost.plan_items = _plan("/common_topic", "/arxiv")
    FakeSchedulerPost.plan_error = FakeSchedulerPost.run_error = None
    FakeSchedulerPost.outcome = "ok"
    FakeSchedulerPost.image = False
    monkeypatch.setattr("mediaguru.pipelines.scheduler.SchedulerPost", FakeSchedulerPost)
    return FakeSchedulerPost


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["3"], (False, 3)),
        (["31"], (False, 31)),
        (["dry", "3"], (True, 3)),
        (["3", "dry"], (True, 3)),
        (["DRY", "3"], (True, 3)),
        (["Dry", "1"], (True, 1)),
        (["0"], (False, 0)),  # the range is the service's business (ValidationError)
        ([], None),
        (["dry"], None),
        (["1", "2"], None),
        (["dry", "1", "2"], None),
        (["abc"], None),
        (["-1"], None),
        (["+3"], None),
        (["١٢"], None),  # Arabic-Indic digits: str.isdigit() is true, int() would accept them
        (["3.5"], None),
        (["3d"], None),
        (["dry", "dry", "3"], None),
        (["dry", "dry"], None),
    ],
)
def test_scheduler_args(tokens: list[str], expected: tuple[bool, int] | None) -> None:
    assert cli._scheduler_args(tokens) == expected


def test_scheduler_is_a_chat_word_and_a_help_row() -> None:
    assert "scheduler" in cli.CHAT_WORDS
    assert any(command.startswith("/scheduler [dry] DAYS") for command, _ in cli.CHAT_COMMANDS)
    assert "/scheduler [dry] DAYS" in runner.invoke(cli.app, ["chat"], input="/help\n/quit\n").output


def test_backslash_scheduler_means_slash_scheduler() -> None:
    assert cli._normalize_command("\\scheduler 3") == "/scheduler 3"
    assert cli._normalize_command("\\SCHEDULER dry 3") == "/SCHEDULER dry 3"


def test_chat_accepts_backslash_scheduler(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="\\scheduler dry 2\n\\quit\n")
    assert res.exit_code == 0, res.output
    assert fake_sched.runs == [{"days": 2, "dry_run": True, "thread": False}]


@pytest.mark.parametrize("line", ["/scheduler", "/scheduler dry", "/scheduler 1 2", "/scheduler x", "/scheduler -1"])
def test_chat_scheduler_bad_arguments_print_the_usage_and_run_nothing(
    line: str, fake_sched: type[FakeSchedulerPost]
) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"{line}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("usage: /scheduler [dry] DAYS") == 1
    assert fake_sched.instances == []
    assert fake_sched.runs == []


def test_chat_scheduler_shows_the_plan_and_runs_when_yes(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 2\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "2 scheduled post(s)" in res.output
    assert "2030-01-02 07:00" in res.output
    assert "2030-01-02 19:00" in res.output
    assert "/common_topic" in res.output
    assert "/arxiv" in res.output
    assert "Draft and save these" not in res.output
    assert fake_sched.runs == [{"days": 2, "dry_run": False, "thread": False}]
    assert "drafting 2030-01-02 07:00" in res.output
    assert "drafting 2030-01-02 19:00" in res.output
    assert "li pt" in res.output  # the saved drafts are shown
    assert "subject of /common_topic: saved 2030-01-02 07:00, image no" in res.output
    assert "subject of /arxiv: saved 2030-01-02 19:00, image no" in res.output
    assert "OK" not in res.output  # nothing was published
    assert "2 posts saved; start run_scheduler to publish them" in res.output


def test_chat_scheduler_asks_for_confirmation_and_runs_when_agreed(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/scheduler 2\ny\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Draft and save these 2 posts for run_scheduler to publish?" in res.output
    assert len(fake_sched.runs) == 1
    assert "nothing scheduled" not in res.output


def test_chat_scheduler_confirmation_can_be_declined(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/scheduler 2\nn\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Draft and save these 2 posts for run_scheduler to publish?" in res.output
    assert "nothing scheduled" in res.output
    assert "2 scheduled post(s)" in res.output  # the plan was shown
    assert fake_sched.runs == []
    assert "posts saved" not in res.output


def test_chat_scheduler_end_of_input_at_the_question_declines(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat"], input="/scheduler 2\n")
    assert res.exit_code == 1, res.output  # nothing was confirmed: not a success for a script that wanted posts
    assert "nothing scheduled: no confirmation" in res.output
    assert "use --yes to skip the question" in res.output
    assert "unattended" not in res.output
    assert fake_sched.runs == []


@pytest.mark.parametrize("line", ["/scheduler dry 2", "/scheduler 2 dry", "/scheduler DRY 2"])
def test_chat_scheduler_dry_never_asks(line: str, fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat"], input=f"{line}\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "Draft and save these" not in res.output
    assert "validating 2030-01-02 07:00" in res.output
    assert "drafting 2030" not in res.output
    assert "dry-run" in res.output
    assert "scheduler finished: 2/2 posts OK (dry run, nothing saved)" in res.output
    assert "posts saved" not in res.output
    assert fake_sched.runs == [{"days": 2, "dry_run": True, "thread": False}]


def test_chat_scheduler_follows_the_thread_toggle(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/thread on\n/scheduler 1\n/thread off\n/scheduler 1\n/quit\n")
    assert res.exit_code == 0, res.output
    assert [r["thread"] for r in fake_sched.runs] == [True, False]


def test_chat_scheduler_passes_the_days_to_the_plan_and_the_run(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 7\n/quit\n")
    assert res.exit_code == 0, res.output
    assert fake_sched.plans == [7]  # the plan shown is the plan that runs: it is not made twice
    assert fake_sched.runs[0]["days"] == 7


def test_chat_scheduler_empty_plan_says_so_and_runs_nothing(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.plan_items = []
    res = runner.invoke(cli.app, ["chat"], input="/scheduler 1\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "nothing to schedule" in res.output
    assert "already passed today" in res.output
    assert "Draft and save these" not in res.output
    assert fake_sched.runs == []


def test_chat_scheduler_invalid_posts_on_a_dry_run_exit_1(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "failed"
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler dry 2\n/quit\n")
    assert res.exit_code == 1
    assert "FAILED" in res.output
    assert "scheduler finished: 0/2 posts OK (dry run, nothing saved)" in res.output


def test_chat_scheduler_pipeline_error_is_one_red_line_per_post_and_exits_1(
    fake_sched: type[FakeSchedulerPost],
) -> None:
    fake_sched.outcome = "error"
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 2\n/quit\n")
    assert res.exit_code == 1
    assert res.output.count("/arxiv failed: no new arXiv q-fin paper") == 1
    assert res.output.count("/common_topic failed: no new arXiv q-fin paper") == 1
    assert "FAILED" not in res.output
    assert "0 posts saved; start run_scheduler to publish them" in res.output


@pytest.mark.parametrize("line", ["/scheduler 2", "/scheduler dry 2"])
def test_chat_scheduler_a_warning_is_shown_and_exits_1(line: str, fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "warning"
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"{line}\n/quit\n")
    assert res.exit_code == 1
    assert res.output.count("warning: cannot write the arXiv blacklist") == 2


def test_chat_scheduler_shows_when_an_image_was_saved(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.image = True
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 1\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "saved 2030-01-02 07:00, image yes" in res.output


def test_chat_scheduler_markup_in_an_error_is_not_interpreted(
    fake_sched: type[FakeSchedulerPost], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sched.plan_items = _plan("/arxiv")

    async def boom(self: Any, days: int, **kw: Any) -> Any:  # noqa: ARG001  # ruff: ignore[unused-async]
        from mediaguru.pipelines.scheduler import ScheduledResult, SchedulerRun

        plan = self.plan(days)
        result = ScheduledResult(plan[0], error="bad [/red] tag [x]")
        kw["on_result"](result)
        return SchedulerRun(plan, [result])

    monkeypatch.setattr(fake_sched, "arun", boom)
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 1\n/quit\n")
    assert res.exit_code == 1
    assert "bad [/red] tag [x]" in res.output


def test_chat_scheduler_ctrl_c_stops_it_and_exits_1(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.run_error = KeyboardInterrupt()
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 2\n/help\n/quit\n")
    assert res.exit_code == 1
    assert "scheduler stopped" in res.output
    assert "the posts already saved stay saved" in res.output
    assert "posts saved;" not in res.output
    assert "/scheduler [dry] DAYS" in res.output  # the chat went on (/help)


@pytest.mark.parametrize(
    "error", [ConfigError("nothing to schedule: set scheduler"), ValidationError("days must be 1 to 31")]
)
def test_chat_scheduler_plan_error_is_one_red_line_and_the_chat_goes_on(
    error: Exception, fake_sched: type[FakeSchedulerPost]
) -> None:
    fake_sched.plan_error = error
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 2\n/help\n/quit\n")
    assert res.exit_code == 0, res.output
    assert res.output.count(str(error)) == 1
    assert "scheduled post(s)" not in res.output
    assert "/scheduler [dry] DAYS" in res.output  # /help still works afterwards
    assert fake_sched.runs == []


def test_chat_scheduler_failure_is_remembered_after_later_commands(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "error"
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 1\n/help\n/nope\n/quit\n")
    assert res.exit_code == 1


def test_chat_scheduler_declined_or_empty_does_not_mask_an_earlier_failure(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "error"
    res = runner.invoke(cli.app, ["chat"], input="/scheduler 1\ny\n/scheduler 1\nn\n/quit\n")
    assert res.exit_code == 1


@pytest.mark.parametrize("days", ["0", "32"])
def test_chat_scheduler_days_out_of_range_is_one_red_line_with_the_real_service(days: str) -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input=f"/scheduler {days}\n/help\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "whole number from 1 to 31" in " ".join(res.output.split())
    assert "/scheduler [dry] DAYS" in res.output


def test_chat_scheduler_without_the_setting_is_one_red_line_with_the_real_service() -> None:
    res = runner.invoke(cli.app, ["chat", "-y"], input="/scheduler 2\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "nothing to schedule: set scheduler" in " ".join(res.output.split())


# -- the `scheduler` CLI command


def test_scheduler_is_a_cli_command_and_not_the_queue() -> None:
    names = {c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands}
    assert "scheduler" in names
    assert "schedule" not in names  # `schedule` is a sub-app (the post queue)
    assert "arxiv" not in names
    assert "common_topic" not in names
    assert "resume" not in names


def test_scheduler_command_help_describes_it() -> None:
    res = run("scheduler", "--help")
    assert res.exit_code == 0
    assert "--dry-run" in res.output
    assert "--yes" in res.output
    assert "--thread" in res.output
    assert "DAYS" in res.output
    assert "run_scheduler" in res.output


def test_scheduler_command_runs_after_confirmation(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "2"], input="y\n")
    assert res.exit_code == 0, res.output
    assert "2 scheduled post(s)" in res.output
    assert "Draft and save these 2 posts for run_scheduler to publish?" in res.output
    assert "2 posts saved; start run_scheduler to publish them" in res.output
    assert fake_sched.runs == [{"days": 2, "dry_run": False, "thread": False}]


def test_scheduler_command_declined_sends_nothing_and_exits_0(fake_sched: type[FakeSchedulerPost]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "2"], input="n\n")
    assert res.exit_code == 0, res.output
    assert "nothing scheduled" in res.output
    assert fake_sched.runs == []


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_scheduler_command_yes_skips_the_question(flag: str, fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", "3", flag)
    assert res.exit_code == 0, res.output
    assert "Draft and save these" not in res.output
    assert fake_sched.runs == [{"days": 3, "dry_run": False, "thread": False}]


def test_scheduler_command_dry_run_never_asks_and_saves_nothing(fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", "2", "--dry-run")
    assert res.exit_code == 0, res.output
    assert "Draft and save these" not in res.output
    assert "validating" in res.output
    assert "posts saved" not in res.output
    assert "nothing saved" in res.output
    assert "dry-run" in res.output
    assert fake_sched.runs == [{"days": 2, "dry_run": True, "thread": False}]


def test_scheduler_command_thread_option_is_passed(fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", "1", "--thread", "-y")
    assert res.exit_code == 0, res.output
    assert fake_sched.runs == [{"days": 1, "dry_run": False, "thread": True}]


def test_scheduler_command_options_may_come_before_the_days(fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", "--dry-run", "--thread", "4")
    assert res.exit_code == 0, res.output
    assert fake_sched.runs == [{"days": 4, "dry_run": True, "thread": True}]


@pytest.mark.parametrize("days", ["1", "31"])
def test_scheduler_command_accepts_the_edges_of_the_range(days: str, fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", days, "-y")
    assert res.exit_code == 0, res.output
    assert fake_sched.runs[0]["days"] == int(days)


@pytest.mark.parametrize("days", ["0", "32", "-1", "abc", "2.5"])
def test_scheduler_command_days_outside_1_to_31_is_a_usage_error(
    days: str, fake_sched: type[FakeSchedulerPost]
) -> None:
    res = run("scheduler", "-y", "--", days)
    assert res.exit_code == 2
    assert fake_sched.instances == []
    assert fake_sched.runs == []


def test_scheduler_command_needs_the_days_argument(fake_sched: type[FakeSchedulerPost]) -> None:
    res = run("scheduler", "-y")
    assert res.exit_code == 2
    assert fake_sched.instances == []


def test_scheduler_command_invalid_posts_on_a_dry_run_exit_1(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "failed"
    res = run("scheduler", "2", "--dry-run")
    assert res.exit_code == 1
    assert "FAILED" in res.output
    assert "scheduler finished: 0/2 posts OK" in res.output


def test_scheduler_command_pipeline_error_exits_1(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.outcome = "error"
    res = run("scheduler", "1", "-y")
    assert res.exit_code == 1
    assert "failed: no new arXiv q-fin paper" in res.output


def test_scheduler_command_ctrl_c_exits_1(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.run_error = KeyboardInterrupt()
    res = run("scheduler", "2", "-y")
    assert res.exit_code == 1
    assert "scheduler stopped" in res.output


def test_scheduler_command_empty_plan_exits_0(fake_sched: type[FakeSchedulerPost]) -> None:
    fake_sched.plan_items = []
    res = run("scheduler", "1")
    assert res.exit_code == 0, res.output
    assert "nothing to schedule" in res.output
    assert fake_sched.runs == []


@pytest.mark.parametrize(
    "error", [ConfigError("nothing to schedule: set scheduler"), ValidationError("days must be 1 to 31")]
)
def test_scheduler_command_library_error_exits_2_with_one_line(
    error: Exception, fake_sched: type[FakeSchedulerPost]
) -> None:
    fake_sched.plan_error = error
    res = run("scheduler", "2", "-y")
    assert res.exit_code == 2
    assert f"error: {error}" in res.output
    assert fake_sched.runs == []


def test_scheduler_command_without_the_setting_exits_2_with_the_real_service() -> None:
    res = run("scheduler", "2", "--yes")
    assert res.exit_code == 2
    assert "nothing to schedule" in " ".join(res.output.split())


def test_chat_banner_shows_versions_and_llm_choice() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/quit\n")
    for needle in (
        "mediaguru",
        "pyllmrouter 0.4.5",
        "ollama (auto)",
        "qwen3:8b",
        "gemini-2.5-flash-image",
        "/write SUBJECT",
    ):
        assert needle in res.output


def test_chat_free_text_never_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(_self: object, text: str) -> str:  # ruff: ignore[unused-async]
        return f"echo {text}"

    monkeypatch.setattr("mediaguru.cli.TalkSession.atalk", fake)
    res = runner.invoke(cli.app, ["chat", "-y"], input="hi\n/quit\n")
    assert "echo hi" in res.output
    assert not FakeMG.calls


def test_chat_write_needs_a_subject() -> None:
    res = runner.invoke(cli.app, ["chat"], input="/write\n/quit\n")
    assert "usage: /write SUBJECT" in res.output


# -- scheduled_list and run_scheduler (posts saved on disk) ---------------------------------------------------


class FakeAsyncMG(FakeMG):
    """``FakeMG`` that can also publish through ``apost`` (what the on-disk runner calls)."""

    async def apost(self, text: str, media: Any = None, **kw: Any) -> Report:
        FakeMG.calls.append(("apost", (text, media), kw))
        return Report(tuple(self._result(p, dry_run=kw.get("dry_run", False)) for p in kw["to"]))


def _store(tmp_path: Path) -> Any:
    from mediaguru.scheduled_posts import ScheduledStore  # noqa: PLC0415

    return ScheduledStore(tmp_path)


def _saved(tmp_path: Path, when: datetime, subject: str, *, image: Path | None = None) -> None:
    _store(tmp_path).add(when, subject, [Draft("x", "en", f"text {subject}", 10, 280, ())], image=image, alt="alt")


def test_scheduled_list_chronological_with_image_column(tmp_path: Path) -> None:
    pic = tmp_path / "pic.png"
    pic.write_bytes(b"png")
    _saved(tmp_path, datetime(2099, 1, 3, 9, 0), "third [bold]")  # noqa: DTZ001
    _saved(tmp_path, datetime(2099, 1, 1, 9, 0), "first", image=pic)  # noqa: DTZ001
    _saved(tmp_path, datetime(2099, 1, 2, 9, 0), "second")  # noqa: DTZ001
    res = run("scheduled_list")
    assert res.exit_code == 0
    lines = [ln for ln in res.output.splitlines() if "2099-" in ln]
    assert len(lines) == 3
    for line, (subject, image) in zip(lines, [("first", "yes"), ("second", "no"), ("third [bold]", "no")], strict=True):
        cells = [c.strip() for c in line.strip("│ ").split("│")]
        assert cells[1:] == [subject, image]
    assert "2099-01-01 09:00" in lines[0]


def test_scheduled_list_empty() -> None:
    res = run("scheduled_list")
    assert res.exit_code == 0
    assert "no scheduled posts" in res.output


def test_scheduled_list_json(tmp_path: Path) -> None:
    pic = tmp_path / "pic.png"
    pic.write_bytes(b"png")
    _saved(tmp_path, datetime(2099, 1, 1, 9, 0), "first", image=pic)  # noqa: DTZ001
    [row] = json.loads(run("--json", "scheduled_list").output)
    assert set(row) == {"id", "when", "subject", "image"}
    assert row["subject"] == "first"
    assert row["image"] is True
    assert row["when"].startswith("2099-01-01T09:00")


def test_run_scheduler_once_publishes_due_posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(
        sys.modules, "mediaguru.platforms.x"
    )  # the fit step measures with the real X rules, not the stub
    monkeypatch.setattr(cli, "MediaGuru", FakeAsyncMG)
    _saved(tmp_path, datetime(2000, 1, 1, 9, 0), "past one")  # noqa: DTZ001
    _saved(tmp_path, datetime(2099, 1, 1, 9, 0), "future one")  # noqa: DTZ001
    res = run("run_scheduler", "--once")
    assert res.exit_code == 0
    assert "OK" in res.output
    assert "past one" in res.output
    assert [c[1][0] for c in FakeMG.calls if c[0] == "apost" and not c[2]["dry_run"]] == ["text past one"]
    listing = run("scheduled_list").output
    assert "future one" in listing
    assert "past one" not in listing


def test_run_scheduler_once_failure_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(
        sys.modules, "mediaguru.platforms.x"
    )  # the fit step measures with the real X rules, not the stub
    monkeypatch.setattr(cli, "MediaGuru", FakeAsyncMG)
    FakeMG.fail = {"x"}
    _saved(tmp_path, datetime(2000, 1, 1, 9, 0), "doomed")  # noqa: DTZ001
    res = run("run_scheduler", "--once")
    assert res.exit_code == 1
    assert "FAILED" in res.output
    assert "x: boom" in " ".join(res.output.split())  # the platform answered ok=False, nothing crashed
    assert [p.subject for p in _store(tmp_path).pending()] == ["doomed"]  # still pending, to be retried


def _orphan(tmp_path: Path, subject: str) -> Path:
    """A post claimed two hours ago by a runner that died before finishing it."""
    _saved(tmp_path, datetime(2000, 1, 1, 9, 0), subject)  # noqa: DTZ001
    store = _store(tmp_path)
    [post] = [p for p in store.pending() if p.subject == subject]
    assert store.claim(post)
    running = tmp_path / "scheduled" / f"{post.id}.running"
    ago = time.time() - 2 * 3600
    os.utime(running, (ago, ago))
    return running


def test_scheduled_list_warns_about_a_stale_running_file(tmp_path: Path) -> None:
    running = _orphan(tmp_path, "orphan")
    _saved(tmp_path, datetime(2099, 1, 1, 9, 0), "waiting")  # noqa: DTZ001
    res = run("scheduled_list")
    assert res.exit_code == 0
    assert "waiting" in res.stdout
    warning = " ".join(res.stderr.split())
    assert running.name in warning
    assert "check the account" in warning
    assert f"rename it back to {running.stem}.json" in warning
    assert "orphan" not in res.stdout  # not listed as waiting


def test_scheduled_list_json_stays_parseable_with_a_stale_running_file(tmp_path: Path) -> None:
    running = _orphan(tmp_path, "orphan")
    res = run("--json", "scheduled_list")
    assert json.loads(res.stdout) == []
    assert running.name in " ".join(res.stderr.split())


def test_run_scheduler_once_warns_about_a_stale_running_file_and_does_not_publish_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "MediaGuru", FakeAsyncMG)
    running = _orphan(tmp_path, "orphan")
    res = run("run_scheduler", "--once")
    assert res.exit_code == 0
    assert running.name in " ".join(res.stderr.split())
    assert [c for c in FakeMG.calls if c[0] == "apost"] == []
    assert running.exists()


def test_run_scheduler_loop_warns_about_stale_running_files_every_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = _orphan(tmp_path, "orphan")

    async def fake_forever(_mg: object, _store: object, *, on_round: Any = None, **_kw: Any) -> None:  # ruff: ignore[unused-async]
        on_round([])
        on_round([])
        raise KeyboardInterrupt

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.run_forever", fake_forever)
    res = run("run_scheduler")
    assert " ".join(res.stderr.split()).count(running.name) == 2


def test_run_scheduler_once_shows_each_failed_platform_with_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(
        sys.modules, "mediaguru.platforms.x"
    )  # the fit step measures with the real X rules, not the stub
    monkeypatch.setattr(cli, "MediaGuru", FakeAsyncMG)
    FakeMG.fail = {"x"}
    _store(tmp_path).add(
        datetime(2000, 1, 1, 9, 0),  # noqa: DTZ001
        "half",
        [Draft("x", "en", "x text", 6, 280, ()), Draft("linkedin", "en", "li text", 7, 3000, ())],
    )
    res = run("run_scheduler", "--once")
    assert res.exit_code == 1
    out_ = " ".join(res.output.split())
    assert "FAILED half (x, linkedin)" in out_
    assert "x: boom" in out_
    assert "linkedin: boom" not in out_


def test_show_due_prints_the_error_and_the_warning_of_the_post(tmp_path: Path) -> None:
    from mediaguru.pipelines.scheduled_runner import DueResult  # noqa: PLC0415

    _saved(tmp_path, datetime(2000, 1, 1, 9, 0), "s")  # noqa: DTZ001
    [post] = _store(tmp_path).pending()
    with cli.out.capture() as cap:
        cli._show_due([DueResult(post, [], "no token", "image gone")])
    text = cap.get()
    assert "FAILED" in text
    assert "no token" in text
    assert "image gone" in text


def test_root_and_schedule_help_point_to_the_saved_posts() -> None:
    root = " ".join(run("--help").output.split())
    assert "queue.json" in root
    assert "scheduled_list" in root
    assert "run_scheduler" in root
    group = " ".join(run("schedule", "--help").output.split())
    assert "queue.json" in group
    assert "scheduled_list" in group
    assert "run_scheduler" in group


def test_run_scheduler_loop_uses_ten_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_forever(_mg: object, _store: object, *, interval: float, on_round: Any = None, **_kw: Any) -> None:  # ruff: ignore[unused-async]
        seen["interval"] = interval
        seen["on_round"] = on_round
        raise KeyboardInterrupt

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.run_forever", fake_forever)
    res = run("run_scheduler")
    assert res.exit_code == 0
    assert seen["interval"] == pytest.approx(600.0)
    assert "checking every 10 minutes" in res.output
    assert "stopped" in res.output
