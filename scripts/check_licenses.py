# ruff: noqa: INP001
"""Fail when ``LICENSES/`` holds a licence outside the project policy (run by pre-commit and GitHub Actions)."""

from __future__ import annotations

import sys
from pathlib import Path

# Apache-2.0: code. CC-BY-4.0: everything else. MIT: only the vendored src/mediaguru/humanizer_prompt.py.
ALLOWED_LICENSES = frozenset({"Apache-2.0.txt", "CC-BY-4.0.txt", "MIT.txt"})
LICENSES_DIR = Path(__file__).resolve().parents[1] / "LICENSES"


def find_problem(folder: Path) -> str | None:
    """Return what is wrong with the licence folder, or None when it follows the policy."""
    if not folder.is_dir():
        return f"{folder} not found"
    found = {p.name for p in folder.iterdir() if p.is_file()}
    if not found:
        return f"no licence file in {folder}"
    unexpected = sorted(found - ALLOWED_LICENSES)
    return f"licences outside the policy: {', '.join(unexpected)}" if unexpected else None


def main() -> int:
    """Print the problem, if any, and return the exit code."""
    problem = find_problem(LICENSES_DIR)
    if problem:
        sys.stderr.write(f"error: {problem}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
