"""Scheduled posts: a JSON queue in ``<data_dir>/queue.json`` drained by :meth:`Scheduler.run_once`.

A job is claimed (``pending`` -> ``running``, persisted) **before** it is posted, so no other worker
or process picks it up. A failing job is marked ``failed`` (with the error in ``result``) and never
stops the others (non-stop batch). A job that reached only some platforms is also ``failed`` and is
**not** retried automatically, so nothing is posted twice; its per-platform ``result`` shows what 
went out. A ``running`` job older than the stale timeout (the process died mid-post) is marked 
``failed`` and is never re-posted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mediaguru.config import PLATFORMS
from mediaguru.errors import ConfigError, MediaGuruError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Generator

    from mediaguru.client import MediaGuru

logger = logging.getLogger(__name__)

STATUSES = ("pending", "running", "done", "failed", "cancelled")
QUEUE_FILE = "queue.json"
LOCK_FILE = "queue.lock"
STALE_RUNNING = 3600.0  # seconds a job may stay ``running`` before it is considered interrupted
_LOCK_STALE = 30.0  # a queue lock file older than this belongs to a dead process
_LOCK_TIMEOUT = 10.0
_WRITE_RETRIES = 3
_RETRY_DELAY = 0.05
_INTERRUPTED = {"error": "interrupted; may or may not have been posted"}


@dataclass(frozen=True, slots=True)
class Job:
    """One scheduled post.

    Attributes:
        id: Short unique id.
        at: Unix time the job becomes due.
        text: Post body.
        media: Local media paths.
        alt: Alt text for the media.
        platforms: Target platforms.
        status: ``pending`` (waiting), ``running`` (claimed, being posted), ``done``, ``failed`` or
            ``cancelled``. A stale ``running`` job becomes ``failed`` and is never re-posted.
        result: ``Report.to_dict()`` or ``{"error": ...}`` once the job ran.
        started_at: Unix time the job was claimed (set while ``running``).
    """

    id: str
    at: float
    text: str
    media: tuple[str, ...] = ()
    alt: str | None = None
    platforms: tuple[str, ...] = PLATFORMS
    status: str = "pending"
    result: dict[str, Any] | None = None
    started_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON friendly view (also the on-disk format)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Job:
        """Rebuild a job from :meth:`to_dict` output.

        Args:
            data: Parsed JSON object.

        Returns:
            The job.

        Raises:
            ConfigError: Required fields are missing or malformed.
        """
        try:
            return cls(
                id=str(data["id"]),
                at=float(data["at"]),
                text=str(data["text"]),
                media=tuple(map(str, data.get("media", ()))),
                alt=data.get("alt"),
                platforms=tuple(map(str, data.get("platforms", PLATFORMS))),
                status=str(data.get("status", "pending")),
                result=data.get("result"),
                started_at=None if data.get("started_at") is None else float(data["started_at"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"malformed job in {QUEUE_FILE}: {exc!r}") from exc  # noqa: TRY003


class Scheduler:
    """Queue future posts and publish them when due.

    Example:
        >>> sched = Scheduler(MediaGuru())  # doctest: +SKIP
        >>> sched.add("Hello", at=datetime(2030, 1, 1, 9, 0))  # doctest: +SKIP
        >>> asyncio.run(sched.run_once())  # doctest: +SKIP
    """

    def __init__(self, mg: MediaGuru, *, stale_after: float = STALE_RUNNING) -> None:
        """Bind the scheduler to a client; the queue lives in ``mg.settings.data_dir``.

        Args:
            mg: Client used to publish due jobs.
            stale_after: Seconds after which a ``running`` job counts as
                interrupted (marked ``failed``).
        """
        self.mg = mg
        self.stale_after = stale_after
        self.path = Path(mg.settings.data_dir) / QUEUE_FILE
        self._lock = threading.Lock()
        # finished here but the final write failed; never re-posted
        self._unsaved: dict[str, Job] = {}

    # ------------------------------------------------------------------ public API

    def add(
        self,
        text: str,
        *,
        at: datetime | float,
        media: tuple[str | Path, ...] | list[str | Path] = (),
        alt: str | None = None,
        platforms: tuple[str, ...] | list[str] | None = None,
    ) -> Job:
        """Queue a post.

        Args:
            text: Post body.
            at: When to publish: a ``datetime`` (naive means local time) or a unix timestamp.
            media: Local media paths; they must exist when the job runs.
            alt: Alt text for the media.
            platforms: Targets; default ``settings.platforms``.

        Returns:
            The stored job.

        Raises:
            ValidationError: Empty post or unknown platform.
        """
        targets = tuple(platforms or self.mg.settings.platforms)
        bad = [p for p in targets if p not in PLATFORMS]
        if bad:
            raise ValidationError(f"unknown platform(s): {bad}; expected one of {PLATFORMS}")  # noqa: TRY003
        if not text.strip() and not media:
            raise ValidationError("nothing to schedule: text and media are both empty")  # noqa: TRY003
        when = at.timestamp() if isinstance(at, datetime) else float(at)
        job = Job(uuid.uuid4().hex[:12], when, text, tuple(str(m) for m in media), alt, targets)
        with self._locked():
            self._save([*self._load(), job])
        return job

    def jobs(self, status: str | None = None) -> list[Job]:
        """List jobs ordered by due time.

        Args:
            status: Only jobs with this status; default all.

        Returns:
            The matching jobs.
        """
        with self._locked():
            found = self._load()
        return sorted((j for j in found if status is None or j.status == status), key=lambda j: j.at)

    def cancel(self, job_id: str) -> bool:
        """Cancel a pending job.

        Args:
            job_id: Id from :meth:`add`.

        Returns:
            True when a pending job was cancelled; False when unknown or already finished.
        """
        with self._locked():
            return self._update(job_id, "pending", status="cancelled") is not None

    async def run_once(self, now: float | None = None) -> list[Job]:
        """Publish every pending job that is due; one failure never stops the rest.

        Args:
            now: Clock override (unix time).

        Returns:
            The jobs processed, in their final state.
        """
        moment = time.time() if now is None else now
        self._recover(moment)
        done: list[Job] = []
        for job in [j for j in self.jobs("pending") if j.at <= moment]:
            try:
                with self._locked():
                    claimed = self._update(job.id, "pending", status="running", started_at=moment)
            except (OSError, MediaGuruError):
                logger.exception("cannot claim scheduled job %s; it is skipped", job.id)
                continue
            if claimed is not None:  # absent when cancelled or taken by another process meanwhile
                done.append(await self._run_job(claimed))
        return done

    async def run_forever(self, interval: float = 30.0, *, stop: asyncio.Event | None = None) -> None:
        """Call :meth:`run_once` every ``interval`` seconds until ``stop`` is set.

        Args:
            interval: Seconds between checks.
            stop: Event that ends the loop (checked between rounds).
        """
        stop = stop or asyncio.Event()
        while not stop.is_set():
            try:
                await self.run_once()
            except (MediaGuruError, OSError):
                logger.exception("scheduler round failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval)

    # ------------------------------------------------------------------ internals

    async def _run_job(self, job: Job) -> Job:
        """Publish one job and persist its outcome; never raises."""
        try:
            report = await self.mg.apost(job.text, list(job.media) or None, to=job.platforms, alt=job.alt)  # noqa: E501
            status, result = ("done" if report.ok else "failed"), report.to_dict()
        except MediaGuruError as exc:
            status, result = "failed", {"error": str(exc)}
        except Exception as exc:
            logger.exception("scheduled job %s crashed", job.id)
            status, result = "failed", {"error": f"unexpected {type(exc).__name__}"}
        if status == "failed":
            logger.warning("scheduled job %s failed", job.id)
        final = replace(job, status=status, result=result, started_at=None)
        self._unsaved[job.id] = final
        if await self._persist(final):
            del self._unsaved[job.id]
        return final

    async def _persist(self, job: Job) -> bool:
        """Write a finished job with retries; never raises (the post already went out)."""
        for attempt in range(1, _WRITE_RETRIES + 1):
            try:
                with self._locked():
                    self._update(job.id, None, status=job.status, result=job.result, started_at=None)
            except (OSError, MediaGuruError):
                logger.exception("cannot save the outcome of scheduled job %s (attempt %d)", job.id, attempt)
                await asyncio.sleep(_RETRY_DELAY * attempt)
            else:
                return True
        return False

    def _recover(self, moment: float) -> None:
        """Mark interrupted ``running`` jobs ``failed`` (never re-post) and flush unsaved outcomes."""
        with self._locked():
            jobs = self._load()
            changed = False
            for i, job in enumerate(jobs):
                if job.status != "running":
                    continue
                if job.id in self._unsaved:  # finished in this process; only the write failed
                    jobs[i] = replace(job, status=self._unsaved[job.id].status, result=self._unsaved[job.id].result)
                elif job.started_at is None or moment - job.started_at > self.stale_after:
                    logger.warning("scheduled job %s was interrupted; marked failed, not re-posted", job.id)
                    jobs[i] = replace(job, status="failed", result=dict(_INTERRUPTED), started_at=None)
                else:
                    continue
                changed = True
            if changed:
                self._save(jobs)
        self._unsaved.clear()

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Serialise queue read-modify-write across threads and processes (lock file, O_EXCL)."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock = self.path.with_name(LOCK_FILE)
            deadline = time.monotonic() + _LOCK_TIMEOUT
            while True:
                try:
                    os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                    break
                except (FileExistsError, PermissionError):  # PermissionError: Windows, file being deleted
                    try:
                        if time.time() - lock.stat().st_mtime > _LOCK_STALE:
                            lock.unlink()
                            continue
                    except FileNotFoundError:
                        continue
                    except OSError:
                        logger.debug("cannot inspect the queue lock", exc_info=True)
                    if time.monotonic() > deadline:
                        raise ConfigError(f"timed out waiting for the queue lock {lock}") from None  # noqa: TRY003
                    time.sleep(0.01)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock.unlink()

    def _update(self, job_id: str, only_from: str | None, **changes: Any) -> Job | None:
        """Change one job under the lock held by the caller; ``None`` when absent or in another state."""  # noqa: E501
        jobs = self._load()
        for i, job in enumerate(jobs):
            if job.id == job_id and (only_from is None or job.status == only_from):
                jobs[i] = replace(job, **changes)
                self._save(jobs)
                return jobs[i]
        return None

    def _load(self) -> list[Job]:
        """Read the queue file (missing means empty)."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"cannot read {self.path}: {exc}") from exc  # noqa: TRY003
        if not isinstance(raw, list):
            raise ConfigError(f"{self.path} must contain a JSON list")  # noqa: TRY003
        return [Job.from_dict(item) for item in raw]

    def _save(self, jobs: list[Job]) -> None:
        """Write the queue atomically (temp file in the same directory, then replace)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([j.to_dict() for j in jobs], indent=2, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".queue-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            Path(tmp).replace(self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(tmp).unlink()
            raise
