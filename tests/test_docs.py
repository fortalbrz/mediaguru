"""Drift checks: the machine-readable docs (``llms.txt``, ``llms-full.txt``) must match the code and the templates."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import mediaguru
from mediaguru import cli

ROOT = Path(__file__).resolve().parents[1]
LLMS = (ROOT / "llms.txt").read_text(encoding="utf-8")
FULL = (ROOT / "llms-full.txt").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
SOURCE = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))


def test_readme_points_to_the_machine_readable_docs() -> None:
    assert "llms.txt" in README
    assert "llms-full.txt" in README


def test_llms_links_point_to_existing_files() -> None:
    links = re.findall(r"\]\(([^)#]+)\)", LLMS)
    assert links
    assert [link for link in links if not (ROOT / link).exists()] == []


def test_llms_lists_every_source_module() -> None:
    skipped = {"__init__", "__main__", "_version"}
    modules = [
        p.relative_to(ROOT).as_posix() for p in (ROOT / "src" / "mediaguru").rglob("*.py") if p.stem not in skipped
    ]
    missing = [m for m in modules if m not in LLMS]
    assert not missing, f"llms.txt misses: {missing}"


def test_llms_full_mentions_every_public_symbol() -> None:
    missing = [n for n in mediaguru.__all__ if n not in FULL]
    assert not missing, f"llms-full.txt misses: {missing}"


def test_llms_full_mentions_every_cli_command() -> None:
    names = {c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands}
    for group in cli.app.registered_groups:
        sub = group.typer_instance
        assert sub is not None
        names |= {c.name or getattr(c.callback, "__name__", "") for c in sub.registered_commands}
    missing = [n for n in sorted(names) if n not in FULL and n.replace("_", " ") not in FULL]
    assert not missing, f"llms-full.txt misses CLI commands: {missing}"


def test_llms_full_mentions_every_extra() -> None:
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    for extra in extras:
        assert extra in FULL, f"extra {extra} missing from llms-full.txt"
        assert extra in LLMS, f"extra {extra} missing from llms.txt"


def test_llms_full_mentions_every_environment_variable_of_the_template() -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", example, re.MULTILINE))
    missing = sorted(n for n in names if n not in FULL)
    assert not missing, f"llms-full.txt misses: {missing}"


def test_llms_full_mentions_every_config_key() -> None:
    example = (ROOT / "config.example.toml").read_text(encoding="utf-8")
    keys = set(re.findall(r"^#?\s*([a-z_]+)\s*=", example, re.MULTILINE))
    missing = sorted(k for k in keys if k not in FULL)
    assert not missing, f"llms-full.txt misses config keys: {missing}"


def test_llms_full_mentions_every_server_route_and_tool() -> None:
    api = (ROOT / "src/mediaguru/server/api.py").read_text(encoding="utf-8")
    routes = {m.group(2) for m in re.finditer(r'@app\.(get|post|delete)\("([^"]+)"', api)}
    for route in routes:
        assert route.split("{")[0].rstrip("/") in FULL or route in FULL, route
    mcp = (ROOT / "src/mediaguru/server/mcp.py").read_text(encoding="utf-8")
    for tool in re.findall(r"@mcp\.tool\s+(?:@_guard\s+)?(?:async )?def (\w+)", mcp):
        assert tool in FULL, f"MCP tool {tool} missing from llms-full.txt"


def test_documented_limits_match_the_code() -> None:
    from mediaguru.config import LINKEDIN_LIMIT, X_LIMITS

    for number in (LINKEDIN_LIMIT, *X_LIMITS.values()):
        assert str(number) in FULL
        assert str(number) in LLMS


def test_documented_errors_match_the_code() -> None:
    for name in ("MediaGuruError", "ConfigError", "AuthError", "ValidationError", "PlatformError"):
        assert name in FULL
        assert f"class {name}" in SOURCE


NEW_COMMANDS = ("scheduled_list", "run_scheduler")
NEW_MODULES = ("src/mediaguru/scheduled_posts.py", "src/mediaguru/pipelines/scheduled_runner.py")


def test_scheduled_posts_commands_are_registered_and_documented() -> None:
    names = {c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands}
    for command in NEW_COMMANDS:
        assert command in names, f"{command} is not registered in the CLI"
        assert command in LLMS, f"llms.txt misses {command}"
        assert command in FULL, f"llms-full.txt misses {command}"
        assert command in README, f"README.md misses {command}"


def test_scheduled_posts_modules_are_documented() -> None:
    for module in (*NEW_MODULES, "src/mediaguru/pipelines/scheduler.py"):
        assert (ROOT / module).is_file(), f"{module} no longer exists"
        assert module in LLMS, f"llms.txt misses {module}"
    for symbol in ("ScheduledStore", "SavedPost", "run_due", "run_forever", "SchedulerPost"):
        assert symbol in FULL, f"llms-full.txt misses {symbol}"


def test_the_quoted_root_help_is_the_real_one() -> None:
    quoted = f'Root help: "{cli.app.info.help}"'
    assert quoted in README
    assert quoted in FULL


def test_cancelling_a_saved_post_is_documented() -> None:
    for doc in (README, FULL):
        assert "mediaguru --json scheduled_list" in doc
        assert "<data_dir>/scheduled/<id>.json" in doc
        assert "rename it back to" in doc


def test_docs_do_not_name_constants_that_are_gone() -> None:
    assert "SCHEDULER_POSTS" not in SOURCE
    assert "SCHEDULER_POSTS" not in LLMS
    assert "SCHEDULER_POSTS" not in FULL
    assert "SCHEDULER_COMMANDS" in FULL


def test_makefile_targets_named_after_a_command_run_that_command() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipes = dict(re.findall(r"^([\w-]+):.*\n\t\$\(RUN\) mediaguru (\S+)", makefile, re.MULTILINE))
    names = {c.name or getattr(c.callback, "__name__", "") for c in cli.app.registered_commands}
    assert {"scheduler", "run_scheduler", "scheduled_list"} <= recipes.keys()
    assert {t: command for t, command in recipes.items() if t in names and command != t} == {}
