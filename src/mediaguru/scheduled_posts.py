"""Scheduled posts saved on disk: one JSON file per post, one folder, no database.

Layout under ``<data_dir>/scheduled/``: ``<id>.json`` (waiting), ``<id>.running`` (claimed by a runner),
``done/<id>.json`` (finished, with the outcome) and ``images/<id><suffix>`` (a private copy of the image). A post is
claimed by an atomic rename, so two runners can never publish the same post.
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from mediaguru.drafting import Draft
from mediaguru.errors import ValidationError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SavedPost:
    """One post waiting on disk.

    Attributes:
        id: File stem, unique and sortable by creation time.
        when: Naive local time at which to publish.
        subject: What the post is about.
        drafts: One draft per platform and language.
        image: The saved copy of the image, if any.
        alt: Alt text for the image.
        created: When it was saved.
    """

    id: str
    when: datetime
    subject: str
    drafts: tuple[Draft, ...]
    image: Path | None
    alt: str | None
    created: datetime

    @property
    def has_image(self) -> bool:
        """True when an image is attached."""
        return self.image is not None


def _write_json(path: Path, payload: dict[str, object]) -> None:
    """Write ``payload`` atomically (temp file in the same folder, then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _draft_from_dict(data: dict[str, object]) -> Draft:
    """Rebuild a draft from its ``asdict`` form (JSON lists back to tuples)."""
    fields = dict(data)
    for key in ("problems", "parts"):
        fields[key] = tuple(fields.get(key) or ())  # type: ignore[arg-type]
    return Draft(**fields)  # type: ignore[arg-type]


class ScheduledStore:
    """Reads and writes scheduled posts under ``<data_dir>/scheduled``."""

    def __init__(self, data_dir: Path) -> None:
        """Remember the folder; nothing is created until the first ``add``.

        Args:
            data_dir: The application data folder.
        """
        self._dir = data_dir / "scheduled"

    def add(
        self,
        when: datetime,
        subject: str,
        drafts: Sequence[Draft],
        *,
        image: Path | None = None,
        alt: str | None = None,
    ) -> SavedPost:
        """Save a post.

        Args:
            when: Naive local time at which to publish.
            subject: What the post is about.
            drafts: The drafts to publish; at least one.
            image: Image file to copy next to the post.
            alt: Alt text for the image.

        Returns:
            The saved post.

        Raises:
            ValidationError: When ``drafts`` is empty.
        """
        if not drafts:
            raise ValidationError("a scheduled post needs at least one draft")
        created = datetime.now()  # noqa: DTZ005
        post_id = f"{created:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        saved_image: Path | None = None
        if image is not None:
            saved_image = self._dir / "images" / f"{post_id}{image.suffix}"
            saved_image.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(image, saved_image)
        post = SavedPost(post_id, when, subject, tuple(drafts), saved_image, alt, created)
        _write_json(
            self._dir / f"{post_id}.json",
            {
                "id": post_id,
                "when": when.isoformat(),
                "subject": subject,
                "drafts": [asdict(d) for d in post.drafts],
                "image": saved_image.name if saved_image else None,
                "alt": alt,
                "created": created.isoformat(),
            },
        )
        return post

    def _load(self, path: Path) -> SavedPost:
        """Parse one post file; raises on anything malformed."""
        raw = json.loads(path.read_text(encoding="utf-8"))
        image = raw.get("image")
        return SavedPost(
            id=str(raw["id"]),
            when=datetime.fromisoformat(raw["when"]),
            subject=str(raw["subject"]),
            drafts=tuple(_draft_from_dict(d) for d in raw["drafts"]),
            image=self._dir / "images" / image if image else None,
            alt=raw.get("alt"),
            created=datetime.fromisoformat(raw["created"]),
        )

    def pending(self) -> list[SavedPost]:
        """Posts still waiting, oldest ``when`` first (ties by creation time); unreadable files are skipped."""  # noqa: E501
        posts: list[SavedPost] = []
        for path in sorted(self._dir.glob("*.json")):
            try:
                posts.append(self._load(path))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.warning("skipping unreadable scheduled post %s: %s", path, exc)
        return sorted(posts, key=lambda p: (p.when, p.created))

    def due(self, now: datetime) -> list[SavedPost]:
        """Pending posts whose time has come.

        Args:
            now: Naive local time.

        Returns:
            Those with ``when <= now``, in order.
        """
        return [p for p in self.pending() if p.when <= now]

    def claim(self, post: SavedPost) -> bool:
        """Take ownership of a post by renaming its file to ``.running``.

        Args:
            post: A pending post.

        Returns:
            False when someone else already claimed it.
        """
        try:
            Path(self._dir / f"{post.id}.json").replace(self._dir / f"{post.id}.running")
        except FileNotFoundError:
            return False
        return True

    def finish(self, post: SavedPost, *, ok: bool, results: list[dict[str, object]]) -> None:
        """Record the outcome of a claimed post and release the claim.

        Args:
            post: The claimed post.
            ok: Whether every draft was published.
            results: One entry per publish attempt.
        """
        _write_json(
            self._dir / "done" / f"{post.id}.json",
            {
                "id": post.id,
                "when": post.when.isoformat(),
                "subject": post.subject,
                "drafts": [asdict(d) for d in post.drafts],
                "image": post.image.name if post.image else None,
                "alt": post.alt,
                "created": post.created.isoformat(),
                "ok": ok,
                "results": results,
                "finished": datetime.now().isoformat(),  # noqa: DTZ005
            },
        )
        (self._dir / f"{post.id}.running").unlink(missing_ok=True)
