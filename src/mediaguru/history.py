"""Append-only JSONL log of what was published (``<data_dir>/history.jsonl``). Never stores tokens."""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from mediaguru.models import PostResult

logger = logging.getLogger(__name__)

PREVIEW = 120


class History:
    """Publish log used by ``mediaguru history`` and for de-duplication hints."""

    def __init__(self, directory: Path) -> None:
        """Create the log handle.

        Args:
            directory: Data directory.
        """
        self.path = directory / "history.jsonl"

    def record(self, result: PostResult, text: str) -> None:
        """Append one entry; failures to write are logged, never raised.

        Args:
            result: Outcome of a platform call.
            text: Post text (stored truncated).
        """
        entry = {"at": time.time(), "text": text[:PREVIEW], **result.to_dict()}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("could not write history to %s", self.path)

    def recent(self, limit: int = 20) -> list[dict[str, object]]:
        """Return the newest entries first.

        Args:
            limit: Maximum number of entries.

        Returns:
            Parsed entries; corrupt lines are skipped.
        """
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, object]] = []
        for line in reversed(lines):
            if len(out) >= limit:
                break
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out
