"""Pure helpers behind ``mediaguru init`` (the questions and terminal I/O live in ``cli.py``)."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mediaguru.errors import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

_LANGUAGE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")  # same rule as the config loader


@dataclass(frozen=True, slots=True)
class EnvQuestion:
    """One environment variable ``init`` can ask for.

    Attributes:
        name: Variable name.
        label: What to type.
        secret: Hide the input and mask it in summaries.
    """

    name: str
    label: str
    secret: bool = False


CREDENTIALS: dict[str, tuple[EnvQuestion, ...]] = {
    "x": (
        EnvQuestion("X_CLIENT_ID", "X OAuth 2.0 client id"),
        EnvQuestion("X_CLIENT_SECRET", "X OAuth 2.0 client secret", secret=True),
    ),
    "linkedin": (
        EnvQuestion("LINKEDIN_CLIENT_ID", "LinkedIn client id"),
        EnvQuestion("LINKEDIN_CLIENT_SECRET", "LinkedIn client secret", secret=True),
    ),
}


def read_document(path: Path) -> tuple[dict[str, Any], str]:
    """Read the current config as a plain document.

    Args:
        path: Config file (may not exist).

    Returns:
        ``(document, note)``: ``{}`` when the file is missing; ``{}`` and an explanation
        when it cannot be parsed (the wizard then replaces it, keeping a backup).
    """
    if not path.exists():
        return {}, ""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")), ""
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {}, f"the existing file cannot be read ({exc}); it is replaced (a backup is kept)"


def set_key(document: dict[str, Any], dotted: str, value: object) -> None:
    """Set (or, with None, remove) ``a.b.c`` in a nested document; emptied tables are dropped.

    Args:
        document: Document edited in place.
        dotted: Key path, e.g. ``"llm.provider"``.
        value: New value; None removes the key.
    """
    *parents, leaf = dotted.split(".")
    chain = [document]
    for name in parents:
        chain.append(chain[-1].setdefault(name, {}) if value is not None else chain[-1].get(name, {}))
    if value is None:
        chain[-1].pop(leaf, None)
    else:
        chain[-1][leaf] = value
    for name, table, parent in reversed(list(zip(parents, chain[1:], chain[:-1], strict=True))):
        if not table and parent.get(name) is table:
            del parent[name]


def change_rows(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str, str]]:
    """List the config values that differ.

    Args:
        old: Document before.
        new: Document after.

    Returns:
        ``(key, before, after)`` rows with JSON-ish values (``-`` for absent).
    """
    rows: list[tuple[str, str, str]] = []

    def walk(prefix: str, before: Any, after: Any) -> None:
        if isinstance(after, dict):
            for key in after:
                walk(f"{prefix}{key}.", before.get(key) 
                    if isinstance(before, dict) else None, after[key])
        elif before != after:
            rows.append((prefix.rstrip("."), "-" if before is None \
                else json.dumps(before), json.dumps(after)))

    walk("", old, new)
    return rows


def parse_languages(text: str) -> tuple[str, ...]:
    """Parse a comma separated list of language tags.

    Args:
        text: E.g. ``"pt-BR, en-US"``; empty or ``none`` means no languages.

    Returns:
        The distinct tags in order.

    Raises:
        ValidationError: A tag is not ``xx`` or ``xx-YY``.
    """
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if parts == ["none"]:
        return ()
    bad = [p for p in parts if not _LANGUAGE.match(p)]
    if bad:
        raise ValidationError(f"invalid language tag(s) {', '.join(bad)} "  # noqa: TRY003
                "(expected e.g. pt-BR, en-US)")
    return tuple(dict.fromkeys(parts))
