"""Console-script entry point: ``mediaguru`` / ``python -m mediaguru``."""

from __future__ import annotations

import logging
import sys

from rich.console import Console
from rich.text import Text

from mediaguru.cli import app
from mediaguru.errors import MediaGuruError


def main() -> None:
    """Configure logging and run the CLI; library errors become one red line (exit 2)."""
    for stream in (sys.stdout, sys.stderr):  # styled Unicode text must not crash legacy (cp1252) consoles
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    try:
        app()
    except MediaGuruError as exc:
        Console(stderr=True).print(Text(f"error: {exc}", style="red"))
        sys.exit(2)


if __name__ == "__main__":
    main()
