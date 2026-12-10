"""Console-script entry point: ``mediaguru`` / ``python -m mediaguru``."""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, TextIO

from rich.console import Console
from rich.text import Text

from mediaguru.cli import app
from mediaguru.errors import MediaGuruError

if TYPE_CHECKING:
    from collections.abc import Iterable

_UTF8_CODE_PAGE = 65001


def _is_windows_console(stream: TextIO) -> bool:
    """True for a real Windows console, which Python writes as UTF-16 whatever ``stream.encoding`` says."""  # noqa: E501
    raw = getattr(getattr(stream, "buffer", None), "raw", None)
    return type(raw).__name__ == "_WindowsConsoleIO"


def _set_console_utf8() -> None:
    """On Windows, make the attached console decode UTF-8 bytes (code page 65001) and restore it at exit.

    Needed when stdout is a terminal that is not a plain Windows console stream (IDE terminal, pty): Python then writes
    UTF-8 bytes that the console would decode with the OEM code page (``─`` shown as ``ÔöÇ``).
    """  # noqa: E501
    if sys.platform != "win32":
        return
    import atexit  # noqa: PLC0415
    import ctypes  # noqa: PLC0415

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    previous = kernel32.GetConsoleOutputCP()
    if previous and previous != _UTF8_CODE_PAGE and kernel32.SetConsoleOutputCP(_UTF8_CODE_PAGE):
        atexit.register(kernel32.SetConsoleOutputCP, previous)


def ensure_utf8_streams(streams: Iterable[TextIO] | None = None) -> None:
    """Make stdin/stdout/stderr UTF-8 whatever the environment (no ``PYTHONIOENCODING`` needed).

    Emoji in posts crash on legacy encodings (cp1252 in a pipe, a pty, an IDE terminal). A real Windows console is left
    alone (it handles Unicode itself; forcing UTF-8 bytes there would show mojibake). Undecodable/unencodable
    characters are replaced instead of raising.
    """  # noqa: E501
    for stream in streams if streams is not None else (sys.stdin, sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
        if not hasattr(stream, "reconfigure") or _is_windows_console(stream):
            continue
        if encoding not in {"utf-8", "utf8"}:
            stream.reconfigure(encoding="utf-8", errors="replace")
        else:
            stream.reconfigure(errors="replace")
        if stream.isatty():
            _set_console_utf8()


def main() -> None:
    """Configure streams and logging and run the CLI; library errors become one red line (exit 2)."""
    ensure_utf8_streams()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)  # noqa: E501
    try:
        app()
    except MediaGuruError as exc:
        Console(stderr=True).print(Text(f"error: {exc}", style="red"))
        sys.exit(2)


if __name__ == "__main__":
    main()
