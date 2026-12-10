"""``mediaguru scheduler DAYS --input FILE``: a JSON schedule file used instead of the ``scheduler`` setting."""

from __future__ import annotations

import json
from datetime import datetime, time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import ScheduleEntry, Settings, parse_schedule
from mediaguru.errors import ConfigError
from mediaguru.pipelines.scheduler import SchedulerPost
from tests.pipelines.test_arxiv import StubMG

runner = CliRunner()
FILE_SCHEDULE = [{"hour": "18:30", "post": "/arxiv"}, {"hour": "06:00", "post": "/common_topic"}]


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "mediaguru.toml"
    config.write_text('scheduler = \'[{"hour": "12:00", "post": "/common_topic"}]\'\n', encoding="utf-8")
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(config))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace the command body: record how the ``scheduler`` command called it."""
    calls: list[dict[str, Any]] = []

    def fake(mg: object, **kw: Any) -> bool:
        calls.append(kw)
        return True

    monkeypatch.setattr(cli, "_scheduler_command", fake)
    return calls


def write(tmp_path: Path, content: object, name: str = "plan.json") -> Path:
    path = tmp_path / name
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


# -- parse_schedule ---------------------------------------------------------------------------------------------


def test_parse_schedule_sorts_and_validates() -> None:
    assert parse_schedule(json.dumps(FILE_SCHEDULE)) == (
        ScheduleEntry(time(6, 0), "/common_topic"),
        ScheduleEntry(time(18, 30), "/arxiv"),
    )
    assert parse_schedule(None) == ()
    assert parse_schedule("  ") == ()
    with pytest.raises(ConfigError, match="not valid JSON"):
        parse_schedule("nope")


# -- the command ------------------------------------------------------------------------------------------------


def test_without_input_the_config_schedule_is_used(seen: list[dict[str, Any]]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "2", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert seen == [{"days": 2, "dry_run": True, "yes": False, "thread": False, "schedule": None}]


@pytest.mark.parametrize("flag", ["--input", "-i"])
def test_input_file_replaces_the_config_schedule(flag: str, tmp_path: Path, seen: list[dict[str, Any]]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "3", flag, str(write(tmp_path, FILE_SCHEDULE)), "--yes", "--thread"])
    assert res.exit_code == 0, res.output
    assert seen[0]["schedule"] == (ScheduleEntry(time(6, 0), "/common_topic"), ScheduleEntry(time(18, 30), "/arxiv"))
    assert (seen[0]["days"], seen[0]["yes"], seen[0]["thread"]) == (3, True, True)


def test_input_file_with_a_bom_is_read(tmp_path: Path, seen: list[dict[str, Any]]) -> None:
    path = tmp_path / "bom.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(FILE_SCHEDULE).encode())
    assert runner.invoke(cli.app, ["scheduler", "1", "-i", str(path)]).exit_code == 0
    assert len(seen[0]["schedule"]) == 2


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json", "not valid JSON"),
        ("[]", "lists no posts"),
        ("   ", "lists no posts"),
        ('{"hour": "07:00"}', "JSON list"),
        ([{"hour": "25:00", "post": "/arxiv"}], "HH:MM"),
        ([{"hour": "07:00", "post": "/resume https://e.com"}], "must be one of"),
        ([{"hour": "07:00"}], "entry 1"),
    ],
)
def test_a_bad_input_file_is_one_error_line_and_exit_2(
    content: object, message: str, tmp_path: Path, seen: list[dict[str, Any]]
) -> None:
    path = write(tmp_path, content)
    res = runner.invoke(cli.app, ["scheduler", "1", "-i", str(path)])
    assert res.exit_code == 2
    assert message in res.output.replace("\n", " ")
    assert "plan.json" in res.output.replace("\n", "")
    assert seen == []


def test_a_missing_input_file_is_refused_by_typer_or_reported(tmp_path: Path, seen: list[dict[str, Any]]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "1", "-i", str(tmp_path / "missing.json")])
    assert res.exit_code != 0
    assert seen == []


def test_an_input_directory_is_refused(tmp_path: Path, seen: list[dict[str, Any]]) -> None:
    res = runner.invoke(cli.app, ["scheduler", "1", "-i", str(tmp_path)])
    assert res.exit_code != 0
    assert seen == []


def test_a_file_that_is_not_utf8_is_reported(tmp_path: Path, seen: list[dict[str, Any]]) -> None:
    path = tmp_path / "latin.json"
    path.write_bytes(b'[{"hour": "07:00", "post": "/arxiv"}]\xff\xfe')
    res = runner.invoke(cli.app, ["scheduler", "1", "-i", str(path)])
    assert res.exit_code == 2
    assert "cannot read the schedule" in res.output.replace("\n", " ")


def test_the_help_mentions_the_option() -> None:
    res = runner.invoke(cli.app, ["scheduler", "--help"])
    assert "--input" in res.output
    assert "-i" in res.output


# -- the service ------------------------------------------------------------------------------------------------


def test_the_service_prefers_an_explicit_schedule_over_the_setting(tmp_path: Path) -> None:
    settings = Settings(env={}, data_dir=tmp_path, scheduler=(ScheduleEntry(time(12, 0), "/common_topic"),))
    mine = (ScheduleEntry(time(18, 0), "/arxiv"),)
    settings = Settings(
        env={}, data_dir=tmp_path, scheduler=settings.scheduler, common_topics=("risk",)
    )  # prerequisites of the setting's own entries
    now = datetime(2026, 12, 10, 8, 0)
    svc = SchedulerPost(StubMG(settings), schedule=mine, now=lambda: now)  # type: ignore[arg-type]
    assert [(p.when.hour, p.post) for p in svc.plan(1)] == [(18, "/arxiv")]
    default = SchedulerPost(StubMG(settings), now=lambda: now)  # type: ignore[arg-type]
    assert [(p.when.hour, p.post) for p in default.plan(1)] == [(12, "/common_topic")]


def test_an_explicit_empty_schedule_is_not_replaced_by_the_setting(tmp_path: Path) -> None:
    settings = Settings(env={}, data_dir=tmp_path, scheduler=(ScheduleEntry(time(12, 0), "/arxiv"),))
    svc = SchedulerPost(StubMG(settings), schedule=(), now=datetime.now)  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="--input"):
        svc.plan(1)
