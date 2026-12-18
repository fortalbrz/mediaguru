"""``mediaguru auto_response``: option handling, output and exit codes (the pipeline itself is faked)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import Settings
from mediaguru.pipelines import auto_response as auto_pipeline
from mediaguru.pipelines.auto_response import Options, Outcome
from mediaguru.pipelines.auto_sources import MentionsSource, TimelineSource
from mediaguru.platforms.x_read import XPost

runner = CliRunner()


class _MG:
    """A client that is never used: the pipeline is faked."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()


def _post(post_id: str = "11") -> XPost:
    return XPost(post_id, "hello @me", "7", "10", None, None, "10", ("me",), None)


def _outcome(status: str, **kw: Any) -> Outcome:
    return Outcome(_post(), status, **kw)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "MediaGuru", _MG)
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path))
    monkeypatch.setenv("MEDIAGURU_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def cycle(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake ``run_cycle`` and ``run_forever``: record what the command built and emit ``seen["outcomes"]``."""
    seen: dict[str, Any] = {"outcomes": [], "calls": 0}

    async def fake_cycle(  # ruff: ignore[unused-async]
        mg: Any, state: Any, cursor: Any, users: Any, options: Options, **kw: Any
    ) -> list[Outcome]:
        seen.update(mg=mg, state=state, cursor=cursor, users=users, options=options, kw=kw)
        seen["calls"] += 1
        for outcome in seen["outcomes"]:
            kw["on_outcome"](outcome)
        return list(seen["outcomes"])

    async def fake_forever(mg: Any, state: Any, cursor: Any, users: Any, options: Options, **kw: Any) -> None:
        await fake_cycle(mg, state, cursor, users, options, **kw)
        raise KeyboardInterrupt

    monkeypatch.setattr(auto_pipeline, "run_cycle", fake_cycle)
    monkeypatch.setattr(auto_pipeline, "run_forever", fake_forever)
    return seen


def run(*args: str) -> Any:
    return runner.invoke(cli.app, list(args))


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_auto_response_is_registered_and_in_the_root_help() -> None:
    names = {c.name for c in cli.app.registered_commands}
    assert "auto_response" in names
    assert "auto_response" in _flat(run("--help").output)
    help_ = _flat(run("auto_response", "--help").output)
    for option in ("--source", "--dry", "--once", "--max-depth", "--since-id"):
        assert option in help_


def test_once_dry_prints_the_reply_and_exits_0(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [_outcome("dry", reply="Thanks [bold]a lot[/bold], good point " + "x" * 200)]
    res = run("auto_response", "--once", "--dry")
    assert res.exit_code == 0, res.output
    out_ = _flat(res.output)
    assert "dry 11" in out_
    assert "[bold]a lot[/bold]" in out_  # text from the LLM is never read as markup
    assert "x" * 200 in out_  # the reply is shown in full
    assert "checking every" not in res.output
    assert cycle["calls"] == 1
    assert cycle["options"].dry is True


def test_once_exits_1_when_a_reply_failed(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [
        _outcome("replied", reply="ok", reply_id="99"),
        _outcome("skipped", reason="depth limit"),
        _outcome("failed", reason="X said [/red] no"),
    ]
    res = run("auto_response", "--once")
    assert res.exit_code == 1
    out_ = _flat(res.output)
    assert "replied 11" in out_
    assert "skipped 11: depth limit" in out_
    assert "failed 11: X said [/red] no" in out_


def test_once_exits_0_when_nothing_failed(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [_outcome("replied", reply="ok", reply_id="99"), _outcome("skipped", reason="own comment")]
    assert run("auto_response", "--once").exit_code == 0
    cycle["outcomes"] = []
    assert run("auto_response", "--once").exit_code == 0


def test_the_loop_prints_the_interval_and_each_outcome_as_it_happens(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [_outcome("replied", reply="hi there", reply_id="99")]
    res = run("auto_response")
    assert res.exit_code == 0
    out_ = _flat(res.output)
    assert "checking every 10 minutes (Ctrl+C stops)" in out_
    assert "replied 11: hi there" in out_


def test_the_interval_comes_from_the_settings(cycle: dict[str, Any], tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        "[auto_response]\ninterval = 300\ngap = 5\njitter = 2\nposts = 20\nmin_followers = 4\n", encoding="utf-8"
    )
    res = run("--config", str(cfg), "auto_response")
    assert "checking every 5 minutes (Ctrl+C stops)" in res.output
    options = cycle["options"]
    assert (options.interval, options.gap, options.jitter, options.min_followers) == (300, 5, 2, 4)


def test_ctrl_c_prints_stopped_and_exits_0(cycle: dict[str, Any]) -> None:
    res = run("auto_response")
    assert res.exit_code == 0
    assert "stopped" in res.output


def test_ctrl_c_during_once_prints_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    async def interrupted(*_a: Any, **_kw: Any) -> list[Outcome]:  # ruff: ignore[unused-async]
        raise KeyboardInterrupt

    monkeypatch.setattr(auto_pipeline, "run_cycle", interrupted)
    res = run("auto_response", "--once")
    assert res.exit_code == 0
    assert "stopped" in res.output


def test_source_defaults_to_the_settings_and_the_option_overrides_them(cycle: dict[str, Any]) -> None:
    run("auto_response", "--once")
    assert isinstance(cycle["options"].source, MentionsSource)
    run("auto_response", "--once", "--source", "timeline")
    assert isinstance(cycle["options"].source, TimelineSource)


def test_source_option_overrides_settings(cycle: dict[str, Any], tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[auto_response]\nsource = "timeline"\n', encoding="utf-8")
    run("--config", str(cfg), "auto_response", "--once")
    assert isinstance(cycle["options"].source, TimelineSource)
    run("--config", str(cfg), "auto_response", "--once", "--source", "mentions")
    assert isinstance(cycle["options"].source, MentionsSource)


def test_invalid_source_is_a_usage_error(cycle: dict[str, Any]) -> None:
    res = run("auto_response", "--once", "--source", "feed")
    assert res.exit_code == 2
    assert cycle["calls"] == 0


def test_max_depth_defaults_to_the_settings_and_must_be_positive(cycle: dict[str, Any]) -> None:
    run("auto_response", "--once")
    assert cycle["options"].max_depth == 3
    run("auto_response", "--once", "--max-depth", "5")
    assert cycle["options"].max_depth == 5
    cycle["calls"] = 0
    for bad in ("0", "-1", "x"):
        assert run("auto_response", "--once", "--max-depth", bad).exit_code == 2
    assert cycle["calls"] == 0


def test_since_id_sets_the_cursor_only_when_not_dry(cycle: dict[str, Any], tmp_path: Path) -> None:
    cursor = tmp_path / "x_mentions_cursor.json"
    res = run("auto_response", "--once", "--dry", "--since-id", "123")
    assert res.exit_code == 0
    assert not cursor.exists()
    assert "--since-id" in _flat(res.stderr)  # the note says it is ignored
    res = run("auto_response", "--once", "--since-id", "123")
    assert res.exit_code == 0
    assert json.loads(cursor.read_text(encoding="utf-8")) == {"since_id": "123"}
    assert "--since-id" not in res.stderr


def test_since_id_is_written_before_the_first_cycle(cycle: dict[str, Any], tmp_path: Path) -> None:
    (tmp_path / "x_mentions_cursor.json").write_text('{"since_id": "900"}', encoding="utf-8")
    run("auto_response", "--once", "--since-id", "100")
    assert cycle["cursor"].get() == "100"  # an explicit id wins, also when it is older (it rewinds)


@pytest.mark.parametrize("bad", ["abc", "12a", "-5", "", "1.5", "\u00b2"])
def test_since_id_must_be_digits(bad: str, cycle: dict[str, Any], tmp_path: Path) -> None:
    res = run("auto_response", "--once", "--since-id", bad)
    assert res.exit_code == 2
    assert "since-id" in _flat(res.stderr)
    assert cycle["calls"] == 0
    assert not (tmp_path / "x_mentions_cursor.json").exists()


def test_dry_builds_the_source_in_preview_mode(cycle: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    previews: list[bool] = []
    real = TimelineSource

    def spy(name: str, posts: int, *, preview: bool = False) -> Any:
        previews.append(preview)
        return real(posts, preview=preview)

    monkeypatch.setattr("mediaguru.pipelines.auto_sources.make_source", spy)
    run("auto_response", "--once", "--dry")
    run("auto_response", "--once")
    assert previews == [True, False]


def test_dry_persists_nothing_and_a_real_run_does(
    cycle: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mediaguru.platforms.x_read import XUser  # noqa: PLC0415

    async def writes(_mg: Any, state: Any, cursor: Any, users: Any, _options: Options, **_kw: Any) -> list[Outcome]:  # ruff: ignore[unused-async]
        state.set_me("1", "me")
        state.save()
        cursor.advance("55")
        users.put(XUser("7", "bob", 3))
        return []

    monkeypatch.setattr(auto_pipeline, "run_cycle", writes)
    before = set(tmp_path.rglob("*"))
    assert run("auto_response", "--once", "--dry").exit_code == 0
    assert set(tmp_path.rglob("*")) == before  # no file, no folder, no temp file
    assert run("auto_response", "--once").exit_code == 0
    written = {p.relative_to(tmp_path).as_posix() for p in tmp_path.glob("**/*.json")}
    assert written == {"auto_response/state.json", "x_mentions_cursor.json", "x_users.json"}


def test_a_corrupt_state_is_a_clean_error_before_any_work(cycle: dict[str, Any], tmp_path: Path) -> None:
    state = tmp_path / "auto_response" / "state.json"
    state.parent.mkdir()
    state.write_text("{not json", encoding="utf-8")
    res = run("auto_response", "--once")
    assert res.exit_code == 2
    assert "error:" in res.stderr
    assert cycle["calls"] == 0


def test_a_bad_config_is_a_clean_error(cycle: dict[str, Any], tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[auto_response]\nsource = "feed"\n', encoding="utf-8")
    res = run("--config", str(cfg), "auto_response", "--once")
    assert res.exit_code == 2
    assert "error:" in res.stderr
    assert cycle["calls"] == 0


def test_there_is_no_humanizer_option() -> None:
    assert "humaniz" not in _flat(run("auto_response", "--help").output).lower()


HOSTILE = "hi \x1b[31mred\x1b[0m \x1b]0;x\x07 there"


def _clean(text: str) -> None:
    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\x9b" not in text


def test_a_dry_reply_never_prints_terminal_control_sequences(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [_outcome("dry", reply=HOSTILE)]
    res = run("auto_response", "--once", "--dry")
    assert res.exit_code == 0
    _clean(res.output)
    out_ = _flat(res.output)
    assert "hi" in out_
    assert "red" in out_
    assert "there" in out_


def test_a_reply_and_a_reason_are_stripped_of_every_control_character(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [
        _outcome("replied", reply="a\x9b31m\x7fb\x00c", reply_id="9"),
        _outcome("failed", reason="X said \x1b[2J\x1b]52;c;ZXZpbA==\x07 no"),
        _outcome("skipped", reason="\x1b]0;t\x07why"),
    ]
    res = run("auto_response", "--once")
    _clean(res.output)
    assert "\x7f" not in res.output
    assert "\x00" not in res.output
    out_ = _flat(res.output)
    assert "abc" in out_.replace("31m", "")
    assert "X said" in out_
    assert "no" in out_
    assert "why" in out_


def test_newlines_of_a_dry_reply_are_kept_and_tabs_become_spaces(cycle: dict[str, Any]) -> None:
    cycle["outcomes"] = [_outcome("dry", reply="line one\nline\ttwo")]
    res = run("auto_response", "--once", "--dry")
    assert "line one\nline two" in res.output


def test_since_id_older_than_the_stored_cursor_prints_a_rewind_note(cycle: dict[str, Any], tmp_path: Path) -> None:
    (tmp_path / "x_mentions_cursor.json").write_text('{"since_id": "900"}', encoding="utf-8")
    res = run("auto_response", "--once", "--since-id", "100")
    assert res.exit_code == 0
    note = _flat(res.stderr)
    assert "rewinding the cursor from 900 to 100" in note
    assert "will be answered" in note


def test_since_id_forward_or_without_a_stored_cursor_prints_no_note(cycle: dict[str, Any], tmp_path: Path) -> None:
    assert "rewinding" not in run("auto_response", "--once", "--since-id", "100").stderr  # nothing stored
    assert "rewinding" not in run("auto_response", "--once", "--since-id", "900").stderr  # forward
    assert "rewinding" not in run("auto_response", "--once", "--since-id", "900").stderr  # the same
    (tmp_path / "x_mentions_cursor.json").write_text('{"since_id": "900"}', encoding="utf-8")
    assert "rewinding" not in run("auto_response", "--once", "--dry", "--since-id", "100").stderr  # dry writes nothing
