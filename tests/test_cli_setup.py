"""``mediaguru doctor`` and ``mediaguru init`` through the real CLI (tmp dirs, no network, no LLM)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mediaguru import cli
from mediaguru.config import read_dotenv
from mediaguru.diagnose import LlmProbe, Status

runner = CliRunner()


@pytest.fixture(autouse=True)
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the real ``~/.mediaguru`` (tokens!) out of the tests and no LLM probing."""
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "probe_llm", lambda: None)


def invoke(*args: str, input: str | None = None) -> Any:  # ruff: ignore[builtin-argument-shadowing]
    return runner.invoke(cli.app, list(args), input=input)


# -- doctor ----------------------------------------------------------------------------------------------------


def test_doctor_reports_and_exits_zero_with_only_warnings() -> None:
    res = invoke("doctor")
    assert res.exit_code == 0, res.output
    assert "Config file" in res.output
    assert "X credentials" in res.output
    assert "warning" in res.output


def test_doctor_exits_one_on_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("= = nope", encoding="utf-8")
    res = invoke("--config", str(bad), "doctor")
    assert res.exit_code == 1
    assert "problems found" in res.output
    assert "doctor --fix" in res.output  # not interactive: tells how to repair


def test_doctor_fix_repairs_and_keeps_a_backup(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("= = nope", encoding="utf-8")
    res = invoke("--config", str(bad), "doctor", "--fix")
    assert res.exit_code == 0, res.output
    assert tomllib.loads(bad.read_text(encoding="utf-8"))["platforms"]
    assert list(tmp_path.glob("bad.toml.bak-*"))
    assert "After the fixes" in res.output


def test_doctor_json() -> None:
    data = json.loads(invoke("--json", "doctor").output)
    assert {"level", "title", "detail", "hint", "fixable"} <= set(data[0])
    assert any(row["title"] == "Config file" for row in data)


def test_doctor_shows_llm_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = LlmProbe("0.4.5", (Status("ollama", True, "ok"),), ())
    monkeypatch.setattr(cli, "probe_llm", lambda: probe)
    res = invoke("doctor")
    assert "Chat provider" in res.output
    assert "ollama" in res.output


# -- init ------------------------------------------------------------------------------------------------------


def test_init_writes_config_and_env_and_masks_secrets() -> None:
    res = invoke("init", input="x\nmy-client-id\nmy-very-secret-value-1234\nn\ny\n")
    assert res.exit_code == 0, res.output
    assert "my-very-secret-value-1234" not in res.output  # never echoed
    assert "********" in res.output
    cfg = tomllib.loads(Path("mediaguru.toml").read_text(encoding="utf-8"))
    assert cfg["platforms"] == ["x"]
    env = read_dotenv(Path(".env"))
    assert env["X_CLIENT_ID"] == "my-client-id"
    assert env["X_CLIENT_SECRET"] == "my-very-secret-value-1234"
    assert "Saved" in res.output


def test_init_dry_run_writes_nothing() -> None:
    res = invoke("init", "--dry-run", input="x\nid\nsecret\nn\n")
    assert res.exit_code == 0
    assert "Dry run" in res.output
    assert not Path("mediaguru.toml").exists()
    assert not Path(".env").exists()


def test_init_declined_saves_nothing() -> None:
    res = invoke("init", input="x\nid\nsecret\nn\nn\n")
    assert res.exit_code == 1
    assert "Nothing was saved" in res.output
    assert not Path(".env").exists()


def test_init_ctrl_c_or_eof_cancels() -> None:
    res = invoke("init", input="x\n")
    assert res.exit_code == 1
    assert "Nothing was saved" in res.output


def test_init_reprompts_on_invalid_platform() -> None:
    res = invoke("init", input="tiktok\nx\nid\nsecret\nn\ny\n")
    assert res.exit_code == 0
    assert "choose from" in res.output


def test_init_enter_keeps_existing_credentials() -> None:
    original = "# my notes\nX_CLIENT_ID=old-id\nX_CLIENT_SECRET=old-secret\nOTHER=1\n"
    Path(".env").write_text(original, encoding="utf-8")
    res = invoke("init", input="x\n\n\nn\ny\n")  # keep id, keep secret, no llm, save (platforms changed)
    assert res.exit_code == 0, res.output
    assert Path(".env").read_text(encoding="utf-8") == original  # untouched: nothing to write
    assert not list(Path().glob(".env.bak-*"))


def test_init_merges_a_changed_secret_keeping_comments_and_other_variables() -> None:
    Path(".env").write_text("# my notes\nX_CLIENT_ID=old-id\nX_CLIENT_SECRET=old-secret\nOTHER=1\n", encoding="utf-8")
    res = invoke("init", input="x\n\nnew-secret-value\nn\ny\n")
    assert res.exit_code == 0, res.output
    text = Path(".env").read_text(encoding="utf-8")
    assert "# my notes" in text
    assert "OTHER=1" in text
    assert "X_CLIENT_SECRET=new-secret-value" in text
    assert "old-secret" not in text
    assert list(Path().glob(".env.bak-*"))
    assert "new-secret-value" not in res.output


def test_init_llm_section_and_backup_of_the_previous_config() -> None:
    Path("mediaguru.toml").write_text('platforms = ["x", "linkedin"]\n[http]\ntimeout = 5\n', encoding="utf-8")
    answers = [
        "x,linkedin",  # platforms
        "xid",
        "xsecret",
        "lid",
        "lsecret",  # credentials
        "y",  # set up LLM
        "pt_BR",
        "pt-BR, en-US",  # invalid languages are asked again
        "gold",
        "premium",  # invalid tier is asked again
        "y",  # image
        "ollama",
        "qwen3:8b",  # chat provider / model
        "gemini",
        "",  # image provider / model
        "y",  # save
    ]
    res = invoke("init", input="\n".join(answers) + "\n")
    assert res.exit_code == 0, res.output
    cfg = tomllib.loads(Path("mediaguru.toml").read_text(encoding="utf-8"))
    assert cfg["http"] == {"timeout": 5}  # unrelated settings survive
    assert cfg["llm"] == {
        "languages": ["pt-BR", "en-US"],
        "x_tier": "premium",
        "image": True,
        "provider": "ollama",
        "model": "qwen3:8b",
        "image_provider": "gemini",
    }
    assert list(Path().glob("mediaguru.toml.bak-*"))
    assert "invalid language" in res.output


def test_init_warns_when_env_is_not_git_ignored() -> None:
    Path(".git").mkdir()
    res = invoke("init", "--dry-run", input="x\nid\nsecret\nn\n")
    assert ".gitignore" in res.output
