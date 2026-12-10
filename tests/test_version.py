"""``__version__`` has one source: pyproject.toml."""

from __future__ import annotations

import tomllib
from pathlib import Path

from mediaguru import __version__, _version


def test_version_matches_pyproject() -> None:
    """Regression: ``__init__`` used to hard-code a stale number."""
    root = Path(__file__).resolve().parents[1]
    expected = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert __version__ == expected


def test_falls_back_to_installed_metadata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_version, "_PYPROJECT", tmp_path / "missing.toml")
    assert _version._resolve() == _version.version("mediaguru")


def test_ignores_a_foreign_pyproject(monkeypatch, tmp_path: Path) -> None:
    other = tmp_path / "pyproject.toml"
    other.write_text('[project]\nname = "other"\nversion = "9.9.9"\n', encoding="utf-8")
    monkeypatch.setattr(_version, "_PYPROJECT", other)
    assert _version._resolve() != "9.9.9"
