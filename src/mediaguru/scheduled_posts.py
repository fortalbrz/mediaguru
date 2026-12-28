"""Scheduled posts saved on disk: one JSON file per post, one folder, no database.

Layout under ``<data_dir>/scheduled/``: ``<id>.json`` (waiting), ``<id>.running`` (claimed by a runner),
``done/<id>.json`` (finished, with the outcome) and ``images/<id><suffix>`` (a private copy of the image). A post is
claimed by an atomic rename, so two runners can never publish the same post.

A file is read as the user may have edited it: the id is its file name (a copy whose stored ``id`` differs is skipped),
an aware ``when``/``created`` is converted to naive local time, the image must be a bare name inside ``images/`` and a
UTF-8 BOM is accepted. A file that breaks a rule is logged and skipped, never half-read.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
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
        sent: Results of the attempts that already published some of its drafts (kept for the ``done/`` record).
    """

    id: str
    when: datetime
    subject: str
    drafts: tuple[Draft, ...]
    image: Path | None
    alt: str | None
    created: datetime
    sent: tuple[dict[str, object], ...] = ()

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


def _local(value: datetime) -> datetime:
    """``value`` as naive local time (a hand-edited ``...Z`` or ``+01:00`` is converted, not compared as is)."""
    return value.astimezone().replace(tzinfo=None) if value.tzinfo is not None else value


def _checked_id(post_id: str) -> str:
    """``post_id`` when it can only name a file of the store folder; ValueError otherwise."""
    if not _is_bare_name(post_id):
        raise ValueError(f"post id {post_id!r} is not a plain file name")  # noqa: EM102, TRY003
    return post_id


def _is_bare_name(name: object) -> bool:
    """True for a plain file name: no folder, drive, ``.`` or ``..``."""
    return (
        isinstance(name, str)
        and name not in {"", ".", ".."}
        and not any(c in name for c in "/\\:")
        and Path(name).name == name
    )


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
        """Parse one post file; raises on anything malformed.

        The id is always the file name, so the paths ``claim`` and ``finish`` build stay inside the folder; a file
        whose stored ``id`` differs (a hand-made copy) is refused rather than taken for the post it was copied from.
        The image must be a bare file name inside ``images/``.
        """
        raw = json.loads(path.read_text(encoding="utf-8-sig"))  # utf-8-sig: Notepad and PowerShell add a BOM
        post_id = _checked_id(path.stem)
        if "id" in raw and raw["id"] != post_id:
            raise ValueError(f'its "id" {raw["id"]!r} is not its file name {post_id!r} (a copy?); fix or remove "id"')  # noqa: EM102, TRY003
        image = raw.get("image")
        if image is not None and not _is_bare_name(image):
            raise ValueError(f"image {image!r} must be a file name inside scheduled/images/")  # noqa: EM102, TRY003
        return SavedPost(
            id=post_id,
            when=_local(datetime.fromisoformat(raw["when"])),
            subject=str(raw["subject"]),
            drafts=tuple(_draft_from_dict(d) for d in raw["drafts"]),
            image=self._dir / "images" / image if image else None,
            alt=raw.get("alt"),
            created=_local(datetime.fromisoformat(raw["created"])),
            sent=tuple(raw.get("sent") or ()),
        )

    def _path(self, post: SavedPost, suffix: str, folder: str = "") -> Path:
        """``<folder>/<id><suffix>`` inside the store.

        Raises:
            ValidationError: The id would leave the folder.
        """
        try:
            post_id = _checked_id(post.id)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return self._dir / folder / f"{post_id}{suffix}"

    def pending(self) -> list[SavedPost]:
        """Posts still waiting, oldest ``when`` first (ties by creation time); unreadable files are skipped."""  # noqa: E501
        posts: list[SavedPost] = []
        for path in sorted(self._dir.glob("*.json")):
            try:
                posts.append(self._load(path))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.warning("skipping unreadable scheduled post %s: %s", path, exc)
        return sorted(posts, key=lambda p: (p.when, p.created))

    def stale_running(self, older_than: timedelta = timedelta(hours=1)) -> list[Path]:
        """``.running`` files claimed longer ago than ``older_than``: a runner died (or was stopped) mid-publish.

        Args:
            older_than: How long a claim may last before it counts as left behind.

        Returns:
            Their paths, sorted; empty when the folder does not exist.
        """
        limit = time.time() - older_than.total_seconds()
        stale: list[Path] = []
        for path in sorted(self._dir.glob("*.running")):
            try:
                if path.stat().st_mtime <= limit:
                    stale.append(path)
            except OSError:  # finished (and removed) while we looked
                continue
        return stale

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

        Raises:
            ValidationError: The post id would leave the folder.
        """  # ruff: ignore[docstring-extraneous-exception]
        running = self._path(post, ".running")
        try:
            self._path(post, ".json").replace(running)
        except FileNotFoundError:
            return False
        with contextlib.suppress(OSError):  # the rename kept the save time: date the claim (see stale_running)
            running.touch()
        return True

    def release(
        self,
        post: SavedPost,
        drafts: Sequence[Draft],
        results: list[dict[str, object]],
        error: str | None = None,
    ) -> None:
        """Put a claimed post back as pending with only the ``drafts`` still to publish (its time is unchanged).

        The drafts that were published are dropped from the file, so the next round sends only the rest; ``results``
        are added to the post's ``sent`` history. The new content is written over the claimed ``<id>.running`` (temp
        file, then rename) and that file is renamed to ``<id>.json`` in one step: nothing is ever deleted, so a claim
        another process takes the moment the post is pending again is never lost.

        Args:
            post: The claimed post.
            drafts: The drafts to retry; at least one.
            results: One entry per publish attempt of this round.
            error: Why some drafts were not published (kept as ``last_error``).

        Raises:
            ValidationError: The post id would leave the folder, or ``drafts`` is empty.
        """  # ruff: ignore[docstring-extraneous-exception]
        if not drafts:
            raise ValidationError("a pending post needs at least one draft")
        running = self._path(post, ".running")
        pending = self._path(post, ".json")
        _write_json(
            running,
            {
                "id": post.id,
                "when": post.when.isoformat(),
                "subject": post.subject,
                "drafts": [asdict(d) for d in drafts],
                "image": post.image.name if post.image else None,
                "alt": post.alt,
                "created": post.created.isoformat(),
                "sent": [*post.sent, *results],
                "last_error": error,
            },
        )
        running.replace(pending)

    def _backup(self, post: SavedPost, source: Path) -> Path:
        """Copy ``source`` to ``<id>.bak-<YYYYmmddTHHMMSS>`` (``-2``, ``-3``... when taken); never overwrites."""
        data = source.read_bytes()
        base = self._path(post, f".bak-{datetime.now():%Y%m%dT%H%M%S}")  # noqa: DTZ005 - local like the post ids
        target, n = base, 1
        while True:
            try:
                with target.open("xb") as fh:  # exclusive create: an existing backup is never replaced
                    fh.write(data)
            except FileExistsError:
                n += 1
                target = base.with_name(f"{base.name}-{n}")
                continue
            return target

    def _read_claimed(self, running: Path, post: SavedPost) -> tuple[SavedPost, str | None] | None:
        """The claimed file as it is now and its ``last_error``; None when unreadable or its drafts are not ``post.drafts``."""  # noqa: E501
        try:
            current = self._load(running)
            last_error = json.loads(running.read_text(encoding="utf-8-sig")).get("last_error")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("not replacing the drafts of unreadable scheduled post %s: %s", running, exc)
            return None
        return (current, last_error) if current.drafts == post.drafts else None

    def replace_drafts(self, post: SavedPost, drafts: Sequence[Draft]) -> bool:
        """Swap the drafts of a pending post for ``drafts``, keeping the previous file as ``<id>.bak-<timestamp>``.

        The post is claimed while it is rewritten, so a scheduler cannot publish it meanwhile. A runner may also have
        published part of it (and put the rest back with fewer drafts) between the moment ``post`` was read and the
        claim: the claimed file is read again and, when its drafts are not ``post.drafts``, the claim is undone and
        nothing is replaced, because the stale copy would publish the same drafts twice.
        Everything else (``when``, ``sent``, ``last_error`` ...) comes from the claimed file, so later runner rounds
        and hand edits are kept. Any failure or interruption (Ctrl+C included) before the rewrite puts the claim back,
        so the post is never left stranded as ``.running``. Earlier backups are never overwritten.

        Args:
            post: The pending post as it was read.
            drafts: The new drafts; at least one.

        Returns:
            True when replaced; False when another runner holds the post or its file no longer holds ``post.drafts``
            (or cannot be read).

        Raises:
            ValidationError: The post id would leave the folder, or ``drafts`` is empty.
            OSError: The backup or the rewrite failed (the post is put back unchanged when it can be).
        """  # ruff: ignore[docstring-extraneous-exception]
        if not drafts:
            raise ValidationError("a pending post needs at least one draft")
        if not self.claim(post):
            return False
        running = self._path(post, ".running")
        pending = self._path(post, ".json")
        try:
            claimed = self._read_claimed(running, post)
            if claimed is None:
                running.replace(pending)
                return False
            self._backup(post, running)
            self.release(claimed[0], drafts, [], claimed[1])  # the file's own fields, not the stale ``post``
        except BaseException:  # Ctrl+C or a bug too: never leave the post stranded as .running
            if not pending.exists():  # release is atomic: .json exists only once it has finished
                with contextlib.suppress(OSError):
                    running.replace(pending)
            raise
        return True

    def _moved(self, running: Path, post: SavedPost, when: datetime) -> dict[str, object] | None:
        """The content of the claimed file with its time set to ``when``; None when unreadable or no longer at ``post.when``."""  # noqa: E501
        try:
            raw = json.loads(running.read_text(encoding="utf-8-sig"))
            return {**raw, "when": when.isoformat()} if self._load(running).when == post.when else None
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("not moving unreadable scheduled post %s: %s", running, exc)
            return None

    def reschedule(self, post: SavedPost, when: datetime) -> bool:
        """Move a pending post to another time; everything else in its file stays as it is.

        The post is claimed while it is rewritten, so a runner cannot publish it meanwhile. The claimed file is read
        again: when its time is no longer ``post.when`` (edited by hand, moved by another runner) or it cannot be read,
        the claim is undone and nothing changes. A failure or interruption puts the claim back, so the post is never
        left stranded as ``.running``.

        Args:
            post: The pending post as it was read.
            when: Naive local time at which to publish it instead.

        Returns:
            True when moved; False when another runner holds the post, or its file changed or cannot be read.

        Raises:
            ValidationError: The post id would leave the folder.
            OSError: The rewrite failed (the post is put back unchanged when it can be).
        """  # ruff: ignore[docstring-extraneous-exception]
        if not self.claim(post):
            return False
        running = self._path(post, ".running")
        pending = self._path(post, ".json")
        try:
            moved = self._moved(running, post, when)
            if moved is not None:
                _write_json(running, moved)
            running.replace(pending)
        except BaseException:  # Ctrl+C or a bug too: never leave the post stranded as .running
            if not pending.exists():
                with contextlib.suppress(OSError):
                    running.replace(pending)
            raise
        return moved is not None

    def finish(  # noqa: PLR0913
        self,
        post: SavedPost,
        *,
        ok: bool,
        results: list[dict[str, object]],
        error: str | None = None,
        warning: str | None = None,
        drafts: Sequence[Draft] | None = None,
    ) -> None:
        """Record the outcome of a claimed post and release the claim.

        Args:
            post: The claimed post.
            ok: Whether every draft was published.
            results: One entry per publish attempt.
            error: Why nothing (or not everything) was published.
            warning: A problem that did not stop the post.
            drafts: The drafts that were actually sent, when they differ from the saved ones (over-limit drafts
                shortened just before publishing). They are recorded as ``drafts`` and the saved ones as
                ``fitted_from``; omitted or equal, the record has no ``fitted_from``.

        Raises:
            ValidationError: The post id would leave the folder.
        """  # ruff: ignore[docstring-extraneous-exception]
        sent = post.drafts if drafts is None else tuple(drafts)
        fitted_from = {"fitted_from": [asdict(d) for d in post.drafts]} if sent != post.drafts else {}
        _write_json(
            self._path(post, ".json", "done"),
            {
                "id": post.id,
                "when": post.when.isoformat(),
                "subject": post.subject,
                "drafts": [asdict(d) for d in sent],
                **fitted_from,
                "image": post.image.name if post.image else None,
                "alt": post.alt,
                "created": post.created.isoformat(),
                "ok": ok,
                "results": [*post.sent, *results],
                "error": error,
                "warning": warning,
                "finished": datetime.now().isoformat(),  # noqa: DTZ005
            },
        )
        self._path(post, ".running").unlink(missing_ok=True)
