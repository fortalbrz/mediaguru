"""Tests for the runner of saved scheduled posts (fake clock, fake publisher; no sleeping, no network)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mediaguru.drafting import Draft
from mediaguru.models import PostResult
from mediaguru.pipelines.publishing import PostImage
from mediaguru.pipelines.scheduled_runner import CHECK_SECONDS, DueResult, run_due, run_forever
from mediaguru.scheduled_posts import ScheduledStore

NOW = datetime(2026, 12, 11, 12, 0)  # noqa: DTZ001
DRAFT = Draft("linkedin", "en", "hello", 5, 3000, ())


class Publisher:
    """A fake ``publish_drafts`` that records calls and can fail on demand."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Draft, ...], PostImage | None]] = []
        self.fail_platform = False
        self.crash_on: set[int] = set()

    async def __call__(
        self, mg: object, drafts: Any, *, dry_run: bool = False, image: PostImage | None = None
    ) -> list[tuple[Draft, list[PostResult]]]:
        await asyncio.sleep(0)
        self.calls.append((tuple(drafts), image))
        if len(self.calls) in self.crash_on:
            raise RuntimeError("bug")
        ok = not self.fail_platform
        return [(d, [PostResult("x", ok=ok, error=None if ok else "boom", dry_run=dry_run)]) for d in drafts]


@pytest.fixture
def publisher(monkeypatch: pytest.MonkeyPatch) -> Publisher:
    fake = Publisher()
    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", fake)
    return fake


def draft(text: str) -> Draft:
    return Draft("linkedin", "en", text, len(text), 3000, ())


def clock() -> datetime:
    return NOW


async def test_run_due_publishes_only_due_posts_oldest_first(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(days=1), "yesterday", [draft("yesterday")])
    store.add(NOW - timedelta(days=2), "older", [draft("older")])
    store.add(NOW + timedelta(days=1), "tomorrow", [draft("tomorrow")])
    results = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["older", "yesterday"]
    assert [c[0][0].text for c in publisher.calls] == ["older", "yesterday"]
    assert all(r.ok for r in results)
    assert [p.subject for p in store.pending()] == ["tomorrow"]


async def test_run_due_attaches_the_image_to_every_draft(tmp_path: Path, publisher: Publisher) -> None:
    img = tmp_path / "pic.png"
    img.write_bytes(b"png")
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT, draft("two")], image=img, alt="a chart")
    [result] = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    [(drafts, image)] = publisher.calls
    assert len(drafts) == 2
    assert image == PostImage(post.image, "a chart")  # type: ignore[arg-type]
    assert result.warning is None


async def test_missing_image_posts_without_it_and_warns(tmp_path: Path, publisher: Publisher) -> None:
    img = tmp_path / "pic.png"
    img.write_bytes(b"png")
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT], image=img, alt="x")
    assert post.image is not None
    post.image.unlink()
    [result] = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    assert publisher.calls[0][1] is None
    assert result.ok
    assert result.warning is not None
    assert "image" in result.warning


async def test_partial_failure_is_finished_not_retried(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT])
    publisher.fail_platform = True
    [result] = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    assert not result.ok
    assert result.error is None
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is False
    assert done["results"][0]["error"] == "boom"
    assert await run_due(None, store, now=clock) == []  # type: ignore[arg-type]
    assert len(publisher.calls) == 1


async def test_one_crash_does_not_stop_the_others(
    tmp_path: Path, publisher: Publisher, caplog: pytest.LogCaptureFixture
) -> None:
    store = ScheduledStore(tmp_path)
    first = store.add(NOW - timedelta(hours=2), "first", [DRAFT])
    store.add(NOW - timedelta(hours=1), "second", [draft("two")])
    publisher.crash_on = {1}
    results = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    assert results[0].error == "RuntimeError: bug"
    assert not results[0].ok
    assert results[1].ok
    assert len(publisher.calls) == 2
    done = json.loads((tmp_path / "scheduled" / "done" / f"{first.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is False
    assert store.pending() == []


async def test_a_mediaguru_error_is_reported_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mediaguru.errors import AuthError  # noqa: PLC0415

    async def refuse(*_a: object, **_k: object) -> list[Any]:
        await asyncio.sleep(0)
        raise AuthError("no token")

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", refuse)
    store = ScheduledStore(tmp_path)
    store.add(NOW, "s", [DRAFT])
    [result] = await run_due(None, store, now=clock)  # type: ignore[arg-type]
    assert result.error == "no token"


async def test_two_runners_publish_once(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    for i in range(3):
        store.add(NOW - timedelta(minutes=i + 1), f"p{i}", [draft(f"t{i}")])
    a, b = await asyncio.gather(
        run_due(None, store, now=clock),  # type: ignore[arg-type]
        run_due(None, store, now=clock),  # type: ignore[arg-type]
    )
    assert len(a) + len(b) == 3
    assert sorted(c[0][0].text for c in publisher.calls) == ["t0", "t1", "t2"]


def test_due_result_without_results_is_not_ok(tmp_path: Path) -> None:
    post = ScheduledStore(tmp_path).add(NOW, "s", [DRAFT])
    assert not DueResult(post, [], None, None).ok


async def test_run_forever_checks_every_ten_minutes(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(minutes=1), "now", [DRAFT])
    state = {"now": NOW}
    sleeps: list[float] = []
    rounds: list[list[DueResult]] = []

    async def sleep(seconds: float) -> None:  # ruff: ignore[unused-async]
        sleeps.append(seconds)
        state["now"] += timedelta(seconds=seconds)
        if len(sleeps) == 1:
            store.add(NOW + timedelta(minutes=5), "later", [draft("later")])

    await run_forever(
        None,  # type: ignore[arg-type]
        store,
        now=lambda: state["now"],
        sleep=sleep,
        on_round=rounds.append,
        rounds=3,
    )
    assert pytest.approx(600.0) == CHECK_SECONDS
    assert sleeps == [600.0, 600.0]
    assert [[r.post.subject for r in rnd] for rnd in rounds] == [["now"], ["later"], []]
