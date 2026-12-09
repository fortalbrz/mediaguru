"""Scheduler with a faked ``mg.apost``; the queue file is real (tmp_path)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from typing import Any

import pytest

from mediaguru import MediaGuru, Settings
from mediaguru.errors import AuthError, ConfigError, ValidationError
from mediaguru.models import PostResult, Report
from mediaguru.scheduler import Job, Scheduler
from mediaguru.tokens import TokenStore


class FakeMG:
    """Just enough of MediaGuru: settings + apost."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.calls: list[tuple[Any, ...]] = []
        self.behaviour: dict[str, Any] = {}

    async def apost(self, text: str, media: Any = None, *, to: Any = None, alt: Any = None) -> Report:
        self.calls.append((text, media, tuple(to), alt))
        action = self.behaviour.get(text)
        if isinstance(action, Exception):
            raise action
        if action == "partial":
            return Report((PostResult("x", ok=True, id="1"), PostResult("linkedin", ok=False, error="boom")))
        return Report(tuple(PostResult(p, ok=True, id=f"id-{p}") for p in to))


@pytest.fixture
def fake(settings: Settings) -> FakeMG:
    return FakeMG(settings)


@pytest.fixture
def sched(fake: FakeMG) -> Scheduler:
    return Scheduler(fake)  # type: ignore[arg-type]


def test_add_and_list_sorted(sched: Scheduler, settings: Settings) -> None:
    b = sched.add("b", at=200.0)
    a = sched.add("a", at=100, media=["img.png"], alt="alt", platforms=["x"])
    assert [j.id for j in sched.jobs()] == [a.id, b.id]
    assert a.media == ("img.png",)
    assert a.platforms == ("x",)
    assert b.platforms == settings.platforms
    assert a.status == "pending"
    assert (settings.data_dir / "queue.json").is_file()


def test_add_datetime_is_timestamp(sched: Scheduler) -> None:
    when = datetime(2030, 1, 1, 9, 0)
    assert sched.add("x", at=when).at == when.timestamp()


def test_add_validation(sched: Scheduler) -> None:
    with pytest.raises(ValidationError):
        sched.add("  ", at=1.0)
    with pytest.raises(ValidationError):
        sched.add("hi", at=1.0, platforms=["myspace"])


def test_persistence_across_instances(sched: Scheduler, fake: FakeMG) -> None:
    job = sched.add("hi", at=1.0)
    assert Scheduler(fake).jobs() == [job]  # type: ignore[arg-type]


def test_cancel(sched: Scheduler) -> None:
    job = sched.add("hi", at=1.0)
    assert sched.cancel(job.id) is True
    assert sched.cancel(job.id) is False
    assert sched.cancel("nope") is False
    assert [j.status for j in sched.jobs()] == ["cancelled"]
    assert sched.jobs("pending") == []


async def test_run_once_posts_only_due(sched: Scheduler, fake: FakeMG) -> None:
    due = sched.add("due", at=100.0, media=["a.png"], alt="al", platforms=["x"])
    sched.add("later", at=500.0)
    out = await sched.run_once(now=200.0)
    assert [j.id for j in out] == [due.id]
    assert out[0].status == "done"
    assert out[0].result is not None
    assert out[0].result["ok"] is True
    assert fake.calls == [("due", ["a.png"], ("x",), "al")]
    assert await sched.run_once(now=200.0) == []  # not posted twice
    assert [j.status for j in sched.jobs()] == ["done", "pending"]


async def test_failures_are_isolated(sched: Scheduler, fake: FakeMG) -> None:
    fake.behaviour = {"auth": AuthError("not authorized"), "crash": RuntimeError("secret detail"), "half": "partial"}
    for name in ("auth", "crash", "half", "fine"):
        sched.add(name, at=1.0 + len(name) * 0.001)
    out = {j.text: j for j in await sched.run_once(now=10.0)}
    assert {k: v.status for k, v in out.items()} == {
        "auth": "failed",
        "crash": "failed",
        "half": "failed",
        "fine": "done",
    }
    assert out["auth"].result == {"error": "not authorized"}
    assert out["crash"].result == {"error": "unexpected RuntimeError"}
    assert out["half"].result is not None
    assert out["half"].result["results"][1]["error"] == "boom"
    assert await sched.run_once(now=10.0) == []  # failed jobs are not retried


async def test_job_cancelled_during_run_still_reported(sched: Scheduler, fake: FakeMG) -> None:
    job = sched.add("hi", at=1.0)
    original = fake.apost

    async def cancelling(*a: Any, **k: Any) -> Report:
        sched.cancel(job.id)
        return await original(*a, **k)

    fake.apost = cancelling  # type: ignore[method-assign]
    out = await sched.run_once(now=5.0)
    assert out[0].status == "done"  # posted already, outcome recorded


async def test_run_forever_stops(sched: Scheduler, fake: FakeMG) -> None:
    sched.add("hi", at=0.0)
    stop = asyncio.Event()
    task = asyncio.create_task(sched.run_forever(0.01, stop=stop))
    for _ in range(200):
        if fake.calls:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(fake.calls) == 1


async def test_run_forever_survives_corrupt_queue(sched: Scheduler) -> None:
    sched.path.write_text("{not json", encoding="utf-8")
    stop = asyncio.Event()
    task = asyncio.create_task(sched.run_forever(0.01, stop=stop))
    await asyncio.sleep(0.05)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 2)


def test_corrupt_files(sched: Scheduler) -> None:
    sched.path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        sched.jobs()
    sched.path.write_text('{"a": 1}', encoding="utf-8")
    with pytest.raises(ConfigError):
        sched.jobs()
    sched.path.write_text('[{"id": "1"}]', encoding="utf-8")
    with pytest.raises(ConfigError):
        sched.jobs()


def test_queue_file_is_valid_json_and_no_temp_left(sched: Scheduler) -> None:
    sched.add("hi", at=1.0)
    assert json.loads(sched.path.read_text(encoding="utf-8"))[0]["text"] == "hi"
    assert [p.name for p in sched.path.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_save_failure_cleans_temp(sched: Scheduler, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("mediaguru.scheduler.os.replace", boom)
    with pytest.raises(OSError, match="disk full"):
        sched.add("hi", at=1.0)
    assert [p.name for p in sched.path.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_job_roundtrip() -> None:
    job = Job("i", 1.0, "t", ("m",), "a", ("x",), "done", {"ok": True})
    assert Job.from_dict(job.to_dict()) == job


def test_works_with_real_mediaguru(settings: Settings, store: TokenStore) -> None:
    sched = Scheduler(MediaGuru(settings, store=store))
    assert sched.add("hi", at=1.0).platforms == settings.platforms


# ---------------------------------------------------------------------- running status, stale jobs, locking


async def test_job_is_running_on_disk_before_posting(sched: Scheduler, fake: FakeMG) -> None:
    sched.add("hi", at=1.0)
    seen: list[str] = []
    other = Scheduler(fake)  # type: ignore[arg-type]
    original = fake.apost

    async def spying(*a: Any, **k: Any) -> Report:
        seen.extend(j.status for j in sched.jobs())
        assert await other.run_once(now=5.0) == []  # a second worker must not pick it up
        return await original(*a, **k)

    fake.apost = spying  # type: ignore[method-assign]
    await sched.run_once(now=5.0)
    assert seen == ["running"]
    assert len(fake.calls) == 1
    assert sched.jobs()[0].status == "done"
    assert sched.jobs()[0].started_at is None


def _write_running(sched: Scheduler, started_at: float | None) -> Job:
    job = Job("stale1", 1.0, "hi", status="running", started_at=started_at)
    sched.path.parent.mkdir(parents=True, exist_ok=True)
    sched.path.write_text(json.dumps([job.to_dict()]), encoding="utf-8")
    return job


@pytest.mark.parametrize("started", [None, 100.0])
async def test_stale_running_job_is_failed_never_reposted(
    sched: Scheduler, fake: FakeMG, started: float | None
) -> None:
    _write_running(sched, started)
    assert await sched.run_once(now=100.0 + 3601) == []
    assert fake.calls == []
    job = sched.jobs()[0]
    assert job.status == "failed"
    assert job.result == {"error": "interrupted; may or may not have been posted"}


async def test_fresh_running_job_is_left_alone(sched: Scheduler, fake: FakeMG) -> None:
    _write_running(sched, 100.0)
    await sched.run_once(now=200.0)
    assert fake.calls == []
    assert sched.jobs()[0].status == "running"


async def test_stale_timeout_is_configurable(fake: FakeMG) -> None:
    sched = Scheduler(fake, stale_after=10)  # type: ignore[arg-type]
    _write_running(sched, 100.0)
    await sched.run_once(now=111.0)
    assert sched.jobs()[0].status == "failed"


async def test_failed_final_write_does_not_raise_or_repost(
    sched: Scheduler, fake: FakeMG, monkeypatch: pytest.MonkeyPatch
) -> None:
    sched.add("first", at=1.0)
    sched.add("second", at=2.0)
    real_update = sched._update
    broken = {"on": False}

    def update(job_id: str, only_from: str | None, **changes: Any) -> Job | None:
        if broken["on"] and only_from is None:
            raise OSError("disk full")
        return real_update(job_id, only_from, **changes)

    original = fake.apost

    async def apost(*a: Any, **k: Any) -> Report:
        broken["on"] = True  # claim succeeded; every final write now fails
        return await original(*a, **k)

    monkeypatch.setattr("mediaguru.scheduler._RETRY_DELAY", 0.0)
    monkeypatch.setattr(sched, "_update", update)
    fake.apost = apost  # type: ignore[method-assign]
    out = await sched.run_once(now=10.0)
    assert [j.status for j in out] == ["done", "done"]  # no exception, batch continues
    assert {j.status for j in sched.jobs()} == {"running"}  # writes failed; disk still says running
    broken["on"] = False
    assert await sched.run_once(now=10.0) == []  # flushes the unsaved outcomes, posts nothing again
    assert sorted(c[0] for c in fake.calls) == ["first", "second"]
    assert {j.status for j in sched.jobs()} == {"done"}


def test_stale_queue_lock_is_broken(sched: Scheduler) -> None:
    lock = sched.path.with_name("queue.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("dead", encoding="utf-8")
    os.utime(lock, (1.0, 1.0))
    sched.add("hi", at=1.0)
    assert not lock.exists()


def test_held_queue_lock_times_out(sched: Scheduler, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = sched.path.with_name("queue.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("alive", encoding="utf-8")
    monkeypatch.setattr("mediaguru.scheduler._LOCK_TIMEOUT", 0.05)
    with pytest.raises(ConfigError, match="queue lock"):
        sched.add("hi", at=1.0)
    assert lock.exists()  # not ours; left untouched
