"""CLI tests: MediaGuru, Scheduler, markup and the server are faked; nothing touches the network."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import Settings
from mediaguru.errors import AuthError, ConfigError, ValidationError
from mediaguru.models import PostResult, Report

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

    def fake_serve(kind: str, settings: Settings, *, mg: Any) -> None:
        seen.update(kind=kind, host=settings.host, port=settings.port, mg=mg)

    mod = types.ModuleType("mediaguru.server.serve")
    mod.serve = fake_serve  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mediaguru.server.serve", mod)
    monkeypatch.setitem(sys.modules, "mediaguru.server", types.ModuleType("mediaguru.server"))
    assert run("serve", "mcp", "--host", "0.0.0.0", "--port", "9000").exit_code == 0
    assert (seen["kind"], seen["host"], seen["port"]) == ("mcp", "0.0.0.0", 9000)
    assert isinstance(seen["mg"], FakeMG)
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
