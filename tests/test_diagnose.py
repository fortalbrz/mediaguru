"""Tests for ``mediaguru.diagnose`` (what ``mediaguru doctor`` checks). Offline; the LLM probe is injected."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from mediaguru import diagnose as dg
from mediaguru.config import Settings
from mediaguru.diagnose import Finding, LlmProbe, Status
from mediaguru.tokens import Token, TokenStore

SECRET = "super-secret-value-123456"
ENV = {
    "X_CLIENT_ID": "x-id",
    "X_CLIENT_SECRET": SECRET,
    "LINKEDIN_CLIENT_ID": "li-id",
    "LINKEDIN_CLIENT_SECRET": SECRET,
}


def no_llm() -> LlmProbe | None:
    return None


def probe(chat: tuple[Status, ...] = (), images: tuple[Status, ...] = ()) -> LlmProbe:
    return LlmProbe("0.4.5", chat, images)


def run(
    tmp_path: Path,
    toml: str | None = None,
    env: dict[str, str] | None = None,
    llm: LlmProbe | None = None,
    env_text: str | None = None,
) -> dict[str, Finding]:
    """Diagnose a throw-away config/env pair; returns the findings by title."""
    cfg = tmp_path / "mediaguru.toml"
    if toml is not None:
        cfg.write_text(toml, encoding="utf-8")
    env_file = tmp_path / ".env"
    if env_text is not None:
        env_file.write_text(env_text, encoding="utf-8")
    merged = {"MEDIAGURU_HOME": str(tmp_path / "home"), **(ENV if env is None else env)}
    found = dg.diagnose(cfg if toml is not None else None, merged, env_file, lambda: llm)
    assert SECRET not in repr(found)  # secrets are never shown
    return {f.title: f for f in found}


def test_no_config_file_is_fine(tmp_path: Path) -> None:
    assert run(tmp_path)["Config file"].level == "info"


def test_valid_config(tmp_path: Path) -> None:
    f = run(tmp_path, 'platforms = ["x"]\n')
    assert f["Config file"].level == "ok"
    assert "X credentials" in f
    assert "LinkedIn credentials" not in f  # only the configured platforms are checked


def test_unreadable_toml_is_an_error_with_a_fix(tmp_path: Path) -> None:
    f = run(tmp_path, "this is = = not toml")
    finding = f["Config file"]
    assert finding.level == "error"
    assert finding.fix is not None
    saved = finding.fix.run()
    assert saved is not None
    assert saved.read_text(encoding="utf-8") == "this is = = not toml"
    assert tomllib.loads((tmp_path / "mediaguru.toml").read_text(encoding="utf-8"))["platforms"]
    assert run(tmp_path, (tmp_path / "mediaguru.toml").read_text(encoding="utf-8"))["Config file"].level == "ok"


def test_invalid_value_is_an_error_without_a_fix(tmp_path: Path) -> None:
    finding = run(tmp_path, '[llm]\nx_tier = "gold"\n')["Config file"]
    assert finding.level == "error"
    assert "x_tier" in finding.detail
    assert finding.fix is None


def test_missing_credentials_name_the_variables_only(tmp_path: Path) -> None:
    f = run(tmp_path, env={"X_CLIENT_ID": "id-only"})
    assert f["X credentials"].level == "warn"
    assert "X_CLIENT_SECRET" in f["X credentials"].detail
    assert "X_CLIENT_ID" not in f["X credentials"].detail
    assert "mediaguru init" in f["X credentials"].hint
    assert f["LinkedIn credentials"].level == "warn"


def test_present_credentials_are_ok(tmp_path: Path) -> None:
    assert run(tmp_path)["X credentials"].level == "ok"


def test_authorization(tmp_path: Path) -> None:
    f = run(tmp_path)
    assert f["X authorization"].level == "warn"
    assert "mediaguru auth x" in f["X authorization"].hint
    store = TokenStore(tmp_path / "home", {})
    store.put("x", Token(access_token="a", refresh_token="r", expires_at=9e12))
    store.put("linkedin", Token(access_token="a", expires_at=1.0))
    f = run(tmp_path)
    assert f["X authorization"].level == "ok"
    assert f["LinkedIn authorization"].level == "warn"  # expired and nothing to refresh it with
    assert "expired" in f["LinkedIn authorization"].detail


def test_invalid_forced_redirect_is_an_error(tmp_path: Path) -> None:
    f = run(tmp_path, env={**ENV, "X_AUTHORIZED_REDIRECT_URL": "not a url"})
    assert f["Redirect URI"].level == "error"
    assert "X_AUTHORIZED_REDIRECT_URL" in f["Redirect URI"].detail


def test_non_loopback_host_needs_an_api_key(tmp_path: Path) -> None:
    toml = '[server]\nhost = "0.0.0.0"\n'
    assert run(tmp_path, toml)["Server"].level == "error"
    assert run(tmp_path, toml, env={**ENV, "MEDIAGURU_API_KEY": "k"})["Server"].level == "ok"


def test_loopback_host_is_fine(tmp_path: Path) -> None:
    assert run(tmp_path)["Server"].level == "ok"


def test_env_file_not_ignored_by_git_has_a_fix(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    f = run(tmp_path, env_text="X_CLIENT_SECRET=abc\n")[".env"]
    assert f.level == "warn"
    assert f.fix is not None
    f.fix.run()
    assert run(tmp_path, env_text="X_CLIENT_SECRET=abc\n")[".env"].level == "ok"


def test_no_env_file_no_finding(tmp_path: Path) -> None:
    assert ".env" not in run(tmp_path)


# -- LLM ------------------------------------------------------------------------------------------------------


def test_llm_not_installed_is_only_info(tmp_path: Path) -> None:
    f = run(tmp_path)["LLM drafting"]
    assert f.level == "info"
    assert "mediaguru[llm]" in f.hint


def test_configured_provider_that_cannot_work_is_an_error(tmp_path: Path) -> None:
    chat = (Status("claude-agent-token", False, "claude-agent-sdk not installed"), Status("ollama", True, "ok"))
    f = run(tmp_path, env={**ENV, "LLMROUTER_PROVIDER": "claude-agent-token"}, llm=probe(chat))
    assert f["Chat provider"].level == "error"
    assert "claude-agent-sdk" in f["Chat provider"].detail
    assert "LLMROUTER_PROVIDER" in f["Chat provider"].detail


def test_toml_provider_wins_over_the_environment(tmp_path: Path) -> None:
    chat = (Status("claude-agent-token", False, "no sdk"), Status("ollama", True, "ok"))
    f = run(tmp_path, '[llm]\nprovider = "ollama"\n', {**ENV, "LLMROUTER_PROVIDER": "claude-agent-token"}, probe(chat))
    assert f["Chat provider"].level == "ok"
    assert "ollama" in f["Chat provider"].detail


def test_unknown_provider_is_an_error(tmp_path: Path) -> None:
    f = run(tmp_path, '[llm]\nprovider = "nope"\n', llm=probe((Status("ollama", True, "ok"),)))
    assert f["Chat provider"].level == "error"
    assert "unknown" in f["Chat provider"].detail


def test_auto_detect_uses_the_first_usable(tmp_path: Path) -> None:
    chat = (Status("anthropic", False, "no key"), Status("ollama", True, "ok"))
    f = run(tmp_path, llm=probe(chat))["Chat provider"]
    assert f.level == "ok"
    assert "ollama" in f.detail


def test_no_usable_provider_is_a_warning(tmp_path: Path) -> None:
    f = run(tmp_path, llm=probe((Status("anthropic", False, "no key"),)))["Chat provider"]
    assert f.level == "warn"
    assert "pyllmrouter init" in f.hint


def test_image_backend_required_when_image_is_on(tmp_path: Path) -> None:
    images = (Status("gemini", False, "no key"),)
    assert run(tmp_path, "[llm]\nimage = true\n", llm=probe(images=images))["Image provider"].level == "warn"


def test_no_image_finding_when_nothing_asks_for_images(tmp_path: Path) -> None:
    assert "Image provider" not in run(tmp_path, llm=probe(images=(Status("gemini", False, "no key"),)))


def test_configured_image_provider_that_cannot_work_is_an_error(tmp_path: Path) -> None:
    images = (Status("diffusers", False, "torch not installed"), Status("gemini", True, "ok"))
    f = run(tmp_path, env={**ENV, "LLMROUTER_IMAGE_PROVIDER": "diffusers"}, llm=probe(images=images))
    assert f["Image provider"].level == "error"
    assert "torch" in f["Image provider"].detail


def test_probe_failure_is_reported_not_raised(tmp_path: Path) -> None:
    def boom() -> LlmProbe | None:
        raise dg.ProbeError("probe crashed")

    cfg_env = {"MEDIAGURU_HOME": str(tmp_path / "home"), **ENV}
    found = {f.title: f for f in dg.diagnose(None, cfg_env, tmp_path / ".env", boom)}
    assert found["LLM drafting"].level == "warn"
    assert "probe crashed" in found["LLM drafting"].detail


def test_exit_helpers() -> None:
    fs = [Finding("ok", "a"), Finding("warn", "b")]
    assert not dg.has_errors(fs)
    assert dg.has_errors([*fs, Finding("error", "c")])


@pytest.mark.parametrize("level", ["ok", "info", "warn", "error"])
def test_finding_levels(level: str) -> None:
    assert Finding(level, "t").level == level  # type: ignore[arg-type]


# -- llm_info (used by `mediaguru status`) -----------------------------------------------------------------------


def test_llm_info_explicit_settings_need_no_probing() -> None:
    s = Settings(env={}, llm_provider="ollama", llm_model="qwen3:8b", image_provider="gemini", image_model="img-1")
    info = dg.llm_info(s)
    assert info["provider"] == "ollama"
    assert info["model"] == "qwen3:8b"
    assert info["image_provider"] == "gemini"
    assert info["image_model"] == "img-1"
    assert info["pyllmrouter"]


def test_llm_info_reads_pyllmrouter_environment_variables() -> None:
    env = {"LLMROUTER_PROVIDER": "ollama", "OLLAMA_MODEL": "from-env", "LLMROUTER_IMAGE_PROVIDER": "openai"}
    info = dg.llm_info(Settings(env=env))
    assert (info["provider"], info["model"], info["image_provider"]) == ("ollama", "from-env", "openai")
    assert info["image_model"]  # the backend's own default (or its *_IMAGE_MODEL variable)


def test_llm_info_toml_wins_over_environment() -> None:
    info = dg.llm_info(Settings(env={"LLMROUTER_PROVIDER": "anthropic"}, llm_provider="ollama"))
    assert info["provider"] == "ollama"


def test_llm_info_unknown_provider_is_reported_not_raised() -> None:
    info = dg.llm_info(Settings(env={}, llm_provider="nope", image_provider="nope"))
    assert str(info["provider"]).startswith("(unavailable")
    assert str(info["image_provider"]).startswith("(unavailable")


def test_llm_info_without_pyllmrouter(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "pyllmrouter", None)
    assert dg.llm_info(Settings(env={})) == {"pyllmrouter": None}
