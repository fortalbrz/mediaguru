"""Tests for ``mediaguru.files`` (config / .env writing helpers)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from mediaguru import files
from mediaguru.config import read_dotenv


def test_dump_toml_roundtrips_scalars_lists_and_tables() -> None:
    doc = {
        "platforms": ["x", "linkedin"],
        "data_dir": "~/.mediaguru",
        "server": {"port": 8083, "public_url": "http://127.0.0.1:8083"},
        "http": {"timeout": 30.5, "max_retries": 2},
        "llm": {"image": True, "languages": ["pt-BR", "en-US"], "x_prompt": 'say "hi"\nnow', "deep": {"k": "v"}},
    }
    text = files.dump_toml(doc, "written by test")
    assert text.startswith("# written by test")
    assert tomllib.loads(text) == doc


def test_dump_toml_puts_scalars_before_tables() -> None:
    text = files.dump_toml({"server": {"port": 1}, "data_dir": "d"})
    assert text.index("data_dir") < text.index("[server]")


def test_dump_toml_rejects_unsupported_values() -> None:
    with pytest.raises(TypeError):
        files.dump_toml({"a": [{"b": 1}]})
    with pytest.raises(TypeError):
        files.dump_toml({"a": None})


def test_merge_env_text_updates_in_place_and_appends() -> None:
    existing = "# keep me\nA=1\nexport B=old\n# C=commented\nD=4\n"
    out = files.merge_env_text(existing, {"B": "new value", "C": "3", "E": "x"})
    lines = out.splitlines()
    assert lines[0] == "# keep me"
    assert "A=1" in lines
    assert "B='new value'" in lines  # replaced in place, quoted because of the space
    assert "# C=commented" in lines  # comments are never touched
    assert lines[-2:] == ["C=3", "E=x"]
    assert read_dotenv_text(out)["B"] == "new value"


def test_merge_env_text_new_file_has_header() -> None:
    out = files.merge_env_text("", {"X_CLIENT_ID": "abc"})
    assert out.startswith("# mediaguru environment")
    assert out.endswith("X_CLIENT_ID=abc\n")


def read_dotenv_text(text: str) -> dict[str, str]:
    path = Path("tmp-env-roundtrip")
    path.write_text(text, encoding="utf-8")
    try:
        return read_dotenv(path)
    finally:
        path.unlink()


def test_quote_values_survive_the_dotenv_reader() -> None:
    for value in ["plain", "with space", "it's", 'say "x"', "a#b", "back\\slash", ""]:
        assert read_dotenv_text(files.merge_env_text("", {"V": value}))["V"] == value


def test_mask_hides_secrets() -> None:
    assert files.mask("short") == "********"
    assert files.mask("abcdefghijklmnopqrstuvwxyz") == "********wxyz"
    assert "abcdefghijklmnop" not in files.mask("abcdefghijklmnopqrstuvwxyz")


def test_backup_copies_with_timestamp(tmp_path: Path) -> None:
    f = tmp_path / "mediaguru.toml"
    assert files.backup(f) is None
    f.write_text("a", encoding="utf-8")
    saved = files.backup(f)
    assert saved is not None
    assert saved.name.startswith("mediaguru.toml.bak-")
    assert saved.read_text(encoding="utf-8") == "a"


def test_write_private_creates_directories(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b.txt"
    files.write_private(target, "x")
    assert target.read_text(encoding="utf-8") == "x"


def test_env_file_ignored_by_git(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1", encoding="utf-8")
    assert files.env_file_ignored_by_git(env) is None  # not in a git work tree
    (tmp_path / ".git").mkdir()
    assert files.env_file_ignored_by_git(env) is False
    (tmp_path / ".gitignore").write_text("*.pyc\n.env\n", encoding="utf-8")
    assert files.env_file_ignored_by_git(env) is True


def test_add_to_gitignore_appends_once(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    env = tmp_path / ".env"
    env.write_text("A=1", encoding="utf-8")
    assert files.add_to_gitignore(env) is not None
    assert files.add_to_gitignore(env) is None  # already listed: nothing to do
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines().count(".env") == 1
