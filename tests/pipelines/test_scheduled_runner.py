"""Tests for the runner of saved scheduled posts (fake clock, fake publisher; no sleeping, no network)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from mediaguru.config import ScheduleEntry, Settings
from mediaguru.drafting import Draft
from mediaguru.models import PostResult
from mediaguru.pipelines.publishing import PostImage
from mediaguru.pipelines.scheduled_runner import CHECK_SECONDS, DueResult, run_due, run_forever
from mediaguru.scheduled_posts import ScheduledStore

NOW = datetime(2026, 12, 11, 12, 0)  # noqa: DTZ001
DRAFT = Draft("linkedin", "en", "hello", 5, 3000, ())


class SettingsOnlyMG:
    """What ``_publish`` reads of the client besides ``publish_drafts`` (faked here): the settings, for the fit step."""

    settings = Settings(env={}, data_dir=Path("unused"))


MG = SettingsOnlyMG()


class ScheduledMG:
    """A client whose ``scheduler`` setting posts at 07:00, 13:00 and 19:00."""

    settings = dataclasses.replace(
        SettingsOnlyMG.settings, scheduler=tuple(ScheduleEntry(time(h), "/write risk") for h in (7, 13, 19))
    )


def slot(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute)  # noqa: DTZ001


def waiting(store: ScheduledStore) -> dict[str, datetime]:
    return {p.subject: p.when for p in store.pending()}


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


async def test_run_due_publishes_only_the_oldest_due_post(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(days=1), "yesterday", [draft("yesterday")])
    store.add(NOW - timedelta(days=2), "older", [draft("older")])
    store.add(NOW + timedelta(days=1), "tomorrow", [draft("tomorrow")])
    results = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["older"]
    assert [c[0][0].text for c in publisher.calls] == ["older"]
    assert all(r.ok for r in results)
    assert [p.subject for p in store.pending()] == ["yesterday", "tomorrow"]


async def test_overdue_posts_move_to_the_next_scheduler_hours_in_order(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    for day, subject in ((8, "a"), (9, "b"), (10, "c"), (11, "d")):
        store.add(slot(day, 7), subject, [draft(subject)])
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["a"]
    assert waiting(store) == {"b": slot(11, 13), "c": slot(11, 19), "d": slot(12, 7)}


async def test_taken_hours_push_their_posts_on_only_until_one_is_free(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    for when, subject in (
        (slot(9, 7), "a"),
        (slot(10, 7), "b"),
        (slot(11, 7), "c"),
        (slot(11, 13), "f1"),
        (slot(11, 19), "f2"),
        (slot(12, 19), "after the gaps"),
    ):
        store.add(when, subject, [draft(subject)])
    await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert waiting(store) == {
        "b": slot(11, 13),
        "c": slot(11, 19),
        "f1": slot(12, 7),
        "f2": slot(12, 13),
        "after the gaps": slot(12, 19),
    }


async def test_a_post_saved_for_another_time_is_not_moved(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(slot(10, 7), "a", [draft("a")])
    store.add(slot(11, 7), "b", [draft("b")])
    store.add(slot(11, 12, 30), "by hand", [draft("by hand")])
    await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert waiting(store) == {"by hand": slot(11, 12, 30), "b": slot(11, 13)}


async def test_two_entries_at_the_same_hour_are_one_slot(tmp_path: Path, publisher: Publisher) -> None:
    entries = tuple(ScheduleEntry(time(h), "/write risk") for h in (7, 7, 19))
    mg = ScheduledMG()
    mg.settings = dataclasses.replace(mg.settings, scheduler=entries)
    store = ScheduledStore(tmp_path)
    for subject in ("a", "b", "c"):
        store.add(slot(11, 7), subject, [draft(subject)])
    await run_due(mg, store, now=clock)  # type: ignore[arg-type]
    assert waiting(store) == {"b": slot(11, 19), "c": slot(12, 7)}


async def test_a_single_due_post_moves_nothing(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(slot(11, 7), "a", [draft("a")])
    store.add(slot(11, 13), "next", [draft("next")])
    await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert waiting(store) == {"next": slot(11, 13)}


async def test_the_next_due_post_goes_out_when_the_oldest_cannot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    for day, subject in ((9, "broken"), (10, "b"), (11, "c")):
        store.add(slot(day, 7), subject, [draft(subject)])

    async def fake(mg: object, drafts: Any, *, dry_run: bool = False, image: object = None) -> Any:
        await asyncio.sleep(0)
        return [(d, [PostResult("linkedin", ok=d.text != "broken", error="refused")]) for d in drafts]

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", fake)
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert [(r.post.subject, r.ok) for r in results] == [("broken", False), ("b", True)]
    assert waiting(store) == {"broken": slot(9, 7), "c": slot(11, 13)}  # the failed one is retried next round


async def test_nothing_is_postponed_when_no_post_goes_out(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(slot(10, 7), "a", [draft("a")])
    store.add(slot(11, 7), "b", [draft("b")])
    publisher.fail_platform = True
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["a", "b"]
    assert waiting(store) == {"a": slot(10, 7), "b": slot(11, 7)}


async def test_a_post_out_on_one_platform_only_postpones_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(slot(10, 7), "a", [Draft("x", "en", "a", 1, 280, ()), draft("a")])
    store.add(slot(11, 7), "b", [draft("b")])

    async def fake(mg: object, drafts: Any, *, dry_run: bool = False, image: object = None) -> Any:
        await asyncio.sleep(0)
        return [(d, [PostResult(d.platform, ok=d.platform == "linkedin", error="down")]) for d in drafts]

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", fake)
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["a"]
    assert waiting(store) == {"a": slot(10, 7), "b": slot(11, 13)}


async def test_without_scheduler_hours_the_others_wait_for_the_next_rounds(
    tmp_path: Path, publisher: Publisher, caplog: pytest.LogCaptureFixture
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(slot(10, 7), "a", [draft("a")])
    store.add(slot(11, 7), "b", [draft("b")])
    with caplog.at_level("WARNING", logger="mediaguru.pipelines.scheduled_runner"):
        await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert waiting(store) == {"b": slot(11, 7)}
    assert "no scheduler hours" in caplog.text
    [second] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert second.post.subject == "b"


async def test_a_postponement_is_logged_and_a_failing_one_does_not_stop_the_others(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = ScheduledStore(tmp_path)
    for day, subject in ((9, "a"), (10, "b"), (11, "c")):
        store.add(slot(day, 7), subject, [draft(subject)])
    real = store.reschedule

    def reschedule(post: Any, when: datetime) -> bool:
        if post.subject == "b":
            raise PermissionError("locked")
        return real(post, when)

    monkeypatch.setattr(store, "reschedule", reschedule)
    with caplog.at_level("WARNING", logger="mediaguru.pipelines.scheduled_runner"):
        [result] = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert result.ok
    assert waiting(store) == {"b": slot(10, 7), "c": slot(11, 19)}
    assert "postponed from 2026-12-11 07:00 to 2026-12-11 19:00" in caplog.text
    assert "cannot postpone" in caplog.text


async def test_run_due_attaches_the_image_to_every_draft(tmp_path: Path, publisher: Publisher) -> None:
    img = tmp_path / "pic.png"
    img.write_bytes(b"png")
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT, draft("two")], image=img, alt="a chart")
    [result] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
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
    [result] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert publisher.calls[0][1] is None
    assert result.ok
    assert result.warning is not None
    assert "image" in result.warning


async def test_a_failed_post_stays_pending_and_is_retried(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT])
    publisher.fail_platform = True
    [result] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert not result.ok
    assert result.remaining == (DRAFT,)
    assert not (tmp_path / "scheduled" / "done" / f"{post.id}.json").exists()
    [pending] = store.pending()
    assert pending.id == post.id
    assert pending.when == NOW
    publisher.fail_platform = False
    [again] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert again.ok
    assert len(publisher.calls) == 2
    assert store.pending() == []
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is True
    assert [r["ok"] for r in done["results"]] == [False, True]  # the failed attempt is kept in the history


async def test_only_the_platform_that_failed_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    on_x, on_linkedin = Draft("x", "en", "short", 5, 280, ()), Draft("linkedin", "en", "long", 4, 3000, ())
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [on_x, on_linkedin])
    sent: list[list[str]] = []
    linkedin_up = False

    async def fake(mg: object, drafts: Any, *, dry_run: bool = False, image: object = None) -> Any:
        await asyncio.sleep(0)
        sent.append([d.platform for d in drafts])
        return [(d, [PostResult(d.platform, ok=d.platform == "x" or linkedin_up, error="down")]) for d in drafts]

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", fake)
    [first] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert first.remaining == (on_linkedin,)
    [pending] = store.pending()
    assert pending.drafts == (on_linkedin,)  # X is confirmed, so it is gone from the saved post
    linkedin_up = True
    [second] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert second.ok
    assert sent == [["x", "linkedin"], ["linkedin"]]  # X is never posted twice
    assert store.pending() == []
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert [(r["platform"], r["ok"]) for r in done["results"]] == [("x", True), ("linkedin", False), ("linkedin", True)]


async def test_a_thread_that_stopped_half_way_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = Draft("x", "en", "a\n---\nb", 1, 280, (), ("a", "b"))
    store = ScheduledStore(tmp_path)
    store.add(NOW, "s", [thread])

    async def fake(mg: object, drafts: Any, *, dry_run: bool = False, image: object = None) -> Any:
        await asyncio.sleep(0)
        return [(thread, [PostResult("x", ok=True), PostResult("x", ok=False, error="1 tweet(s) not sent")])]

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", fake)
    [result] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert result.remaining == ()  # a retry would repeat the first tweet
    assert not result.ok
    assert store.pending() == []


async def test_a_crashed_post_may_be_public_so_the_others_wait(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    first = store.add(NOW - timedelta(hours=2), "first", [DRAFT])
    store.add(NOW - timedelta(hours=1), "second", [draft("two")])
    publisher.crash_on = {1}
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert results[0].error == "RuntimeError: bug (some platforms may already have been posted: check the accounts)"
    assert not results[0].ok
    assert len(results) == len(publisher.calls) == 1
    done = json.loads((tmp_path / "scheduled" / "done" / f"{first.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is False
    assert done["error"] == results[0].error
    assert waiting(store) == {"second": slot(11, 13)}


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
    [result] = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert result.error == "no token"
    assert result.remaining == (DRAFT,)  # nothing was sent, so the post stays and is retried
    assert [p.subject for p in store.pending()] == ["s"]


async def test_two_runners_publish_one_post_between_them(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    for i in range(3):
        store.add(NOW - timedelta(minutes=i + 1), f"p{i}", [draft(f"t{i}")])
    snapshot = store.due(NOW)  # both runners see the same stale list, so claim() is what decides
    monkeypatch.setattr(store, "due", lambda _now: snapshot)
    a, b = await asyncio.gather(
        run_due(MG, store, now=clock),  # type: ignore[arg-type]
        run_due(MG, store, now=clock),  # type: ignore[arg-type]
    )
    assert len(a) + len(b) == 1
    assert [c[0][0].text for c in publisher.calls] == ["t2"]  # the oldest
    assert sorted(p.subject for p in store.pending()) == ["p0", "p1"]


async def test_a_failing_finish_still_postpones_the_others(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(hours=2), "first", [DRAFT])
    store.add(NOW - timedelta(hours=1), "second", [draft("two")])
    real = store.finish
    calls: list[str] = []

    def finish(post: Any, **kw: Any) -> None:
        calls.append(post.subject)
        if post.subject == "first":
            raise PermissionError("disk")
        real(post, **kw)

    monkeypatch.setattr(store, "finish", finish)
    results = await run_due(ScheduledMG(), store, now=clock)  # type: ignore[arg-type]
    assert calls == ["first"]
    assert [r.post.subject for r in results] == ["first"]
    assert len(publisher.calls) == 1
    assert waiting(store) == {"second": slot(11, 13)}


async def test_a_claim_that_raises_is_skipped(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(hours=2), "first", [DRAFT])
    store.add(NOW - timedelta(hours=1), "second", [draft("two")])
    real = store.claim

    def claim(post: Any) -> bool:
        if post.subject == "first":
            raise PermissionError("locked")
        return real(post)

    monkeypatch.setattr(store, "claim", claim)
    results = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["second"]
    assert len(publisher.calls) == 1


async def test_run_forever_survives_a_failing_round(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW, "p", [DRAFT])
    calls = {"n": 0}
    real = store.due

    def due(now: datetime) -> list[Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("folder unreadable")
        return real(now)

    store.due = due  # type: ignore[method-assign]
    sleeps: list[float] = []
    rounds: list[list[DueResult]] = []

    async def sleep(seconds: float) -> None:  # ruff: ignore[unused-async]
        sleeps.append(seconds)

    await run_forever(MG, store, now=clock, sleep=sleep, on_round=rounds.append, rounds=2)  # type: ignore[arg-type]
    assert sleeps == [600.0]
    assert [len(r) for r in rounds] == [0, 1]


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, asyncio.CancelledError])
async def test_an_interrupted_publish_is_finished_as_failed_and_never_republished(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT])

    async def stop(*_a: object, **_k: object) -> list[Any]:
        await asyncio.sleep(0)
        raise interrupt

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", stop)
    with pytest.raises(interrupt):
        await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    folder = tmp_path / "scheduled"
    assert not (folder / f"{post.id}.running").exists()
    done = json.loads((folder / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["ok"] is False
    assert done["error"] == "interrupted; may or may not have been posted"
    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", publisher)
    assert await run_due(MG, store, now=clock) == []  # type: ignore[arg-type]
    assert publisher.calls == []


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, asyncio.CancelledError])
async def test_an_interrupted_fit_leaves_the_post_pending_with_its_original_drafts(
    tmp_path: Path, publisher: Publisher, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    store = ScheduledStore(tmp_path)
    over = Draft("x", "en", "a" * 400, 400, 280, ())
    post = store.add(NOW, "s", [over])

    def stop(_settings: object) -> None:
        raise interrupt

    monkeypatch.setattr("mediaguru.drafting.default_chat", stop)
    with pytest.raises(interrupt):
        await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    folder = tmp_path / "scheduled"
    assert not (folder / f"{post.id}.running").exists()
    assert not (folder / "done" / f"{post.id}.json").exists()
    assert publisher.calls == []
    [pending] = store.due(NOW)
    assert pending.id == post.id
    assert pending.drafts == (over,)


async def test_an_interrupt_whose_finish_fails_still_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW, "s", [DRAFT])

    async def stop(*_a: object, **_k: object) -> list[Any]:
        await asyncio.sleep(0)
        raise KeyboardInterrupt

    def finish(*_a: object, **_k: object) -> None:
        raise PermissionError("disk")

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", stop)
    monkeypatch.setattr(store, "finish", finish)
    with pytest.raises(KeyboardInterrupt):
        await run_due(MG, store, now=clock)  # type: ignore[arg-type]


async def test_finish_records_the_error_and_the_warning_of_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def crash(*_a: object, **_k: object) -> list[Any]:
        await asyncio.sleep(0)
        raise RuntimeError("bug")

    monkeypatch.setattr("mediaguru.pipelines.scheduled_runner.publish_drafts", crash)
    img = tmp_path / "pic.png"
    img.write_bytes(b"png")
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT], image=img)
    assert post.image is not None
    post.image.unlink()
    await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    done = json.loads((tmp_path / "scheduled" / "done" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert done["error"].startswith("RuntimeError: bug")  # outcome unknown: recorded, not retried
    assert "image" in done["warning"]


async def test_a_retry_keeps_the_last_error_and_history_in_the_saved_file(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT])
    publisher.fail_platform = True
    await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    raw = json.loads((tmp_path / "scheduled" / f"{post.id}.json").read_text(encoding="utf-8"))
    assert raw["last_error"] == "x: boom"
    assert [r["ok"] for r in raw["sent"]] == [False]
    assert not (tmp_path / "scheduled" / f"{post.id}.running").exists()


@pytest.mark.parametrize("suffix", ["Z", "+00:00"])
async def test_a_hand_edited_aware_time_does_not_stop_the_round(
    tmp_path: Path, publisher: Publisher, suffix: str
) -> None:
    store = ScheduledStore(tmp_path)
    store.add(NOW - timedelta(hours=1), "good", [draft("good")])
    edited = store.add(NOW + timedelta(days=1), "edited", [draft("edited")])
    path = tmp_path / "scheduled" / f"{edited.id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["when"] = f"2026-12-10T06:00:00{suffix}"  # a day before NOW in any time zone
    path.write_text(json.dumps(raw), encoding="utf-8")
    results = await run_due(MG, store, now=clock)  # type: ignore[arg-type]
    assert [r.post.subject for r in results] == ["edited"]  # the older of the two
    assert results[0].ok
    assert [p.subject for p in store.pending()] == ["good"]


async def test_a_leftover_running_file_is_not_published(tmp_path: Path, publisher: Publisher) -> None:
    store = ScheduledStore(tmp_path)
    post = store.add(NOW, "s", [DRAFT])
    assert store.claim(post)  # a runner died here
    assert await run_due(MG, store, now=clock) == []  # type: ignore[arg-type]
    assert publisher.calls == []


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
        MG,  # type: ignore[arg-type]
        store,
        now=lambda: state["now"],
        sleep=sleep,
        on_round=rounds.append,
        rounds=3,
    )
    assert math.isclose(CHECK_SECONDS, 600.0)
    assert sleeps == [600.0, 600.0]
    assert [[r.post.subject for r in rnd] for rnd in rounds] == [["now"], ["later"], []]
