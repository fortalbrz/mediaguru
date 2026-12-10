"""Writing helpers behind ``mediaguru init`` and ``mediaguru doctor``: config TOML, ``.env`` and backups.

Nothing here prints or returns a secret: callers show :func:`mask`-ed values only.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_PLAIN = re.compile(r"[A-Za-z0-9_./:@%+,=-]+")


def backup(path: Path) -> Path | None:
    """Copy ``path`` next to itself with a timestamp suffix.

    Args:
        path: File to back up.

    Returns:
        The backup path, or None when the file does not exist.
    """
    if not path.exists():
        return None
    target = path.with_name(f"{path.name}.bak-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, target)
    return target


def write_private(path: Path, text: str) -> None:
    """Write a file (creating its directory), readable by the owner only where the OS supports it.

    Args:
        path: Target.
        text: Content.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        logger.debug("chmod 600 failed for %s", path, exc_info=True)


def _value(value: Any) -> str:
    """One TOML value (string, bool, int, float or a list of those)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list) and all(isinstance(v, str | int | float | bool) for v in value):
        return "[" + ", ".join(_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} to TOML")  # noqa: TRY003


def dump_toml(document: Mapping[str, Any], header: str = "") -> str:
    """Serialize a (nested) mapping to TOML. Comments of any previous file are not kept.

    Args:
        document: Scalars, lists of scalars and nested tables.
        header: Comment placed on the first line.

    Returns:
        The TOML text; plain keys first, then one ``[table]`` per nested mapping.

    Raises:
        TypeError: A value TOML cannot hold here (None, a list of tables ...).
    """  # ruff: ignore[docstring-extraneous-exception]
    lines = [f"# {header}", ""] if header else []

    def table(name: str, data: Mapping[str, Any]) -> None:
        plain = {k: v for k, v in data.items() if not isinstance(v, Mapping)}
        if name:
            lines.append(f"[{name}]")
        lines.extend(f"{k} = {_value(v)}" for k, v in plain.items())
        if name or plain:
            lines.append("")
        for k, v in data.items():
            if isinstance(v, Mapping):
                table(f"{name}.{k}" if name else k, v)

    table("", document)
    return "\n".join(lines).rstrip("\n") + "\n"


def _quote(value: str) -> str:
    """Quote a dotenv value only when needed. The readers strip the outer quotes and never unescape, so no escaping."""  # noqa: E501
    if _PLAIN.fullmatch(value):
        return value
    return f"'{value}'" if "'" not in value else f'"{value}"'


def merge_env_text(existing: str, updates: Mapping[str, str]) -> str:
    """Set variables in dotenv text, keeping every other line (comments included) untouched.

    Args:
        existing: Current content ("" for a new file).
        updates: Variables to set.

    Returns:
        The new content.
    """
    pending = dict(updates)
    lines = existing.splitlines()
    for index, line in enumerate(lines):
        match = _LINE.match(line)
        if match and not line.lstrip().startswith("#") and match.group(1) in pending:
            lines[index] = f"{match.group(1)}={_quote(pending.pop(match.group(1)))}"
    if pending and lines and lines[-1].strip():
        lines.append("")
    if pending and not existing:
        lines.append("# mediaguru environment (written by `mediaguru init`). Keep this file private.")  # noqa: E501
    lines.extend(f"{name}={_quote(value)}" for name, value in pending.items())
    return "\n".join(lines) + "\n"


def mask(value: str) -> str:
    """Hide a secret for display, keeping only its last characters when it is long enough.

    Args:
        value: The secret.

    Returns:
        A masked string.
    """
    return "*" * 8 + value[-4:] if len(value) >= 16 else "*" * 8


def _git_root(path: Path) -> Path | None:
    """The nearest folder above ``path`` that holds a ``.git``."""
    return next((p for p in path.resolve().parents if (p / ".git").exists()), None)


def env_file_ignored_by_git(env_file: Path) -> bool | None:
    """Tell whether the nearest ``.gitignore`` above ``env_file`` lists it.

    Args:
        env_file: The dotenv file.

    Returns:
        True/False, or None when it is not inside a git working tree.
    """
    root = _git_root(env_file)
    if root is None:
        return None
    try:
        patterns = {p.strip() for p in (root / ".gitignore").read_text(encoding="utf-8").splitlines()}
    except OSError:
        return False
    return env_file.name in patterns or f"/{env_file.name}" in patterns


def add_to_gitignore(env_file: Path) -> Path | None:
    """List ``env_file`` in the repository's ``.gitignore`` (created when missing).

    Args:
        env_file: The dotenv file.

    Returns:
        The ``.gitignore`` that was changed, or None when nothing was needed
        (already listed, or not in a repo).
    """
    root = _git_root(env_file)
    if root is None or env_file_ignored_by_git(env_file):
        return None
    ignore = root / ".gitignore"
    current = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    prefix = "" if not current or current.endswith("\n") else "\n"
    ignore.write_text(f"{current}{prefix}{env_file.name}\n", encoding="utf-8")
    return ignore
