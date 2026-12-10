"""Single source of the package version: ``pyproject.toml``.

In a source checkout the ``pyproject.toml`` two folders above the package is read (so a bumped version shows up at
once, without reinstalling); an installed package uses its metadata, which was built from that same file.
"""  # noqa: E501

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _from_pyproject() -> str | None:
    """The ``[project] version`` of the source checkout, or None outside one."""
    try:
        text = _PYPROJECT.read_text(encoding="utf-8")
    except OSError:
        return None
    if not re.search(r'^name\s*=\s*"mediaguru"', text, re.MULTILINE):
        return None
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


def _resolve() -> str:
    """pyproject.toml of a checkout, else the installed metadata, else ``0.0.0``."""
    if found := _from_pyproject():
        return found
    try:
        return version("mediaguru")
    except PackageNotFoundError:
        return "0.0.0"


__version__ = _resolve()
